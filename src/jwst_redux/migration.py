"""Explicit, local-only workspace relocation with a recoverable per-workspace journal.

Only manifests are rebased; FITS, associations and logs remain byte-for-byte
unchanged. In-place adoption is available when relocation is inappropriate.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .exceptions import JWSTReduxError
from .file_identity import checksum, file_matches
from .models import Exposure, Product, ReductionGroup
from .workspace_paths import (
    DESCRIPTOR,
    atomic_json,
    identity_for,
    identity_key,
    manifest_paths,
    native_sequence,
    proposal_for_root,
    read_json,
    relative_path,
)

JOURNAL = ".workspace-migrations"


@dataclass(frozen=True)
class MigrationItem:
    source: Path
    destination: Path | None
    metadata: dict | None
    issues: tuple[str, ...] = ()

    def record(self, operation: str | None = None):
        return {
            "old_path": str(self.source),
            "new_path": str(self.destination) if self.destination else None,
            "issues": list(self.issues),
            "operation": operation
            or (
                "blocked"
                if self.issues
                else "already assigned"
                if self.source == self.destination
                else "rename directory; rebase manifest; retain original manifest"
            ),
        }


def _from_manifest(path: Path):
    data = read_json(path)
    if data.get("schema_version") != 1 or not isinstance(data.get("runs"), list):
        raise JWSTReduxError("Unsupported legacy manifest")
    groups = [e for e in data["runs"] if e.get("operation") == "group"]
    if groups:
        entry = groups[-1]
        compatible = entry["compatibility"]
        ids = sorted(entry["exposure_identifiers"])
        inputs = entry["archive_inputs"]
        detector = None
    else:
        stages = [e for e in data["runs"] if e.get("operation") in {"stage1", "download"}]
        if not stages:
            raise JWSTReduxError("No exposure provenance; keep in place")
        entry = stages[-1]
        selected = entry["selection"]
        ids = [entry["exposure_identifier"]]
        detector = selected.get("detector")
        compatible = {
            **entry["scientific_dataset"],
            **{
                k: entry[k]
                for k in (
                    "instrument",
                    "exposure_type",
                    "grating",
                    "filter",
                    "subarray",
                    "fixed_slit",
                )
                if k in entry
            },
        }
        inputs = list(
            {
                e["archive_filename"]: {
                    "filename": e["archive_filename"],
                    "uri": e["mast_product_uri"],
                }
                for e in stages
            }.values()
        )
    if not ids or len(ids) != len(set(ids)) or not inputs:
        raise JWSTReduxError("Incomplete or duplicate exposure membership")
    # Metadata-only header inspection, when locally available. Never open FITS for writing.
    header = {}
    raw = path.parent / "raw" / inputs[0]["filename"]
    if not groups and raw.is_file():
        from astropy.io import fits

        header = fits.getheader(raw)
        for card, field in (
            ("INSTRUME", "instrument"),
            ("EXP_TYPE", "exposure_type"),
            ("GRATING", "grating"),
            ("FILTER", "filter"),
            ("SUBARRAY", "subarray"),
            ("FXD_SLIT", "fixed_slit"),
        ):
            if card in header:
                if field in compatible and compatible[field] != str(header[card]).strip():
                    raise JWSTReduxError(f"FITS/provenance mismatch: {card}")
                compatible[field] = str(header[card]).strip()
    exposures = []
    for identifier in ids:
        native_sequence(identifier)
        prefix = f"jw{str(compatible['program_id']).zfill(5)}{str(compatible['observation_id']).zfill(3)}{str(compatible['visit_number']).zfill(3)}_"
        if not identifier.startswith(prefix):
            raise JWSTReduxError(
                "Native exposure ID conflicts with recorded program/observation/visit"
            )
        exposures.append(
            Exposure(
                **{
                    k: compatible.get(k)
                    for k in (
                        "program_id",
                        "observation_id",
                        "visit_number",
                        "target_name",
                        "instrument",
                        "exposure_type",
                        "grating",
                        "filter",
                        "subarray",
                        "fixed_slit",
                    )
                },
                visit_id=None,
                exposure_id=identifier,
                optical_elements=";".join(
                    str(header[k]) for k in ("FILTER", "PUPIL") if header.get(k)
                ),
                is_tso=header.get("TSOVISIT"),
                integration_count=header.get("NINTS"),
                metadata={"targprop": header.get("TARGPROP"), "targname": header.get("TARGNAME")},
            )
        )
    products = []
    for item in inputs:
        matches = [
            identifier
            for identifier in ids
            if item["filename"].startswith(identifier + "_")
            or item["filename"].startswith(identifier + "-")
        ]
        if len(matches) != 1 or Path(item["filename"]).name != item["filename"]:
            raise JWSTReduxError("Archive filename conflicts with exposure membership")
        products.append(Product(item["uri"], item["filename"], exposure_id=matches[0]))
    if {p.exposure_id for p in products} != set(ids):
        raise JWSTReduxError("Archive inputs do not cover the recorded exposures")
    if not groups:
        from .planning.associations import _compatibility_key

        compatible = dict(_compatibility_key(exposures[0], detector))
    group = ReductionGroup(
        entry.get("group_id", ""),
        "",
        tuple(sorted(compatible.items())),
        tuple(exposures),
        tuple(products),
    )
    exposure = None if groups else exposures[0]
    identity = identity_for(group, exposure, detector)
    proposed = relative_path(group, exposure, detector)
    metadata = {
        "schema_version": 1,
        "identity": identity,
        "reduction_id": identity_key(identity),
        "proposed_path": str(proposed),
    }
    metadata["scientific_target"] = entry.get("scientific_target")
    if groups:
        metadata["group_id"] = entry["group_id"]
        metadata["provenance_compatibility"] = entry["compatibility"]
    return proposed, metadata


def preview(root: Path) -> tuple[MigrationItem, ...]:
    """Inspect metadata, destinations and association portability without writing."""
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise JWSTReduxError(f"Workspace root is not a directory: {root}")
    result = []
    for path in manifest_paths(root):
        if (path.parent / DESCRIPTOR).exists():
            metadata = read_json(path.parent / DESCRIPTOR)
            proposed = Path(metadata["proposed_path"])
        else:
            try:
                proposed, metadata = _from_manifest(path)
                proposed = proposal_for_root(root, proposed)
                metadata["proposed_path"] = str(proposed)
            except (JWSTReduxError, KeyError, ValueError, TypeError, OSError) as error:
                result.append(MigrationItem(path.parent, None, None, (str(error),)))
                continue
        if proposed.is_absolute() or ".." in proposed.parts:
            raise JWSTReduxError(f"Unsafe proposed workspace path: {proposed}")
        destination = root / proposed
        if not destination.resolve().is_relative_to(root):
            raise JWSTReduxError(f"Workspace destination escapes root: {destination}")
        issues = []
        if destination.exists() and destination != path.parent:
            issues.append("Destination already exists; no overwrite or merge is permitted")

        # Use recorded member names during preview. Opening cloud-only associations
        # can trigger File Provider hydration; exhaustive byte checks happen on --apply.
        def inspect(value, issues=issues):
            if isinstance(value, dict):
                if "expname" in value and Path(value["expname"]).is_absolute():
                    issues.append("Absolute association member requires in-place adoption")
                for child in value.values():
                    inspect(child)
            elif isinstance(value, list):
                for child in value:
                    inspect(child)

        inspect(read_json(path))
        for directory in (
            path.parent,
            *(path.parent / s for s in ("raw", "stage1", "stage2", "stage3", "logs")),
        ):
            if directory.is_symlink():
                issues.append(f"Symlink requires in-place adoption: {directory}")
        result.append(MigrationItem(path.parent, destination, metadata, tuple(issues)))
    counts = {}
    for item in result:
        counts[item.destination] = counts.get(item.destination, 0) + 1
    return tuple(
        MigrationItem(
            i.source,
            i.destination,
            i.metadata,
            i.issues
            + (
                ("Multiple sources propose the same destination",)
                if i.destination and counts[i.destination] > 1
                else ()
            ),
        )
        for i in result
    )


def _rebase(value, old: Path, new: Path):
    if isinstance(value, dict):
        return {k: _rebase(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_rebase(v, old, new) for v in value]
    if isinstance(value, str) and (value == str(old) or value.startswith(str(old) + os.sep)):
        return str(new) + value[len(str(old)) :]
    return value


def _rename_no_replace(old: Path, new: Path) -> None:
    """Atomic exclusive rename, including a destination created after preview."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function = libc.renamex_np
        function.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = function(os.fsencode(old), os.fsencode(new), 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        function = libc.renameat2
        function.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = function(-100, os.fsencode(old), -100, os.fsencode(new), 1)  # RENAME_NOREPLACE
    else:
        raise JWSTReduxError("Exclusive rename unavailable; use in-place adoption")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(new))


def _finish(journal: Path):
    data = read_json(journal)
    old, new = Path(data["old"]), Path(data["new"])
    if data["status"] in {"complete", "cancelled"}:
        return
    if old.exists() and new.exists():
        raise JWSTReduxError(f"Both migration paths exist; refusing to merge. Inspect {journal}")
    if old.exists():
        for name, digest in data["files"].items():
            if checksum(old / name) != digest:
                raise JWSTReduxError(f"Workspace changed since migration preparation: {old / name}")
        new.parent.mkdir(parents=True, exist_ok=True)
        # A same-filesystem rename is the only supported data operation. No copy/delete fallback.
        if old.stat().st_dev != new.parent.stat().st_dev:
            raise JWSTReduxError("Migration requires one filesystem; use in-place adoption")
        _rename_no_replace(old, new)
    if not new.is_dir():
        raise JWSTReduxError(f"Neither migration directory exists; restore from backup: {journal}")
    current = (new / "manifest.json").read_text()
    rebased = (
        json.dumps(_rebase(json.loads(data["manifest"]), old, new), indent=2, sort_keys=True) + "\n"
    )
    if current not in {data["manifest"], rebased}:
        raise JWSTReduxError(f"Manifest changed during migration; inspect {journal}")
    for name, digest in data["files"].items():
        if name != "manifest.json" and checksum(new / name) != digest:
            raise JWSTReduxError(f"Relocated file failed checksum verification: {new / name}")
    backup = new / ".manifest-before-relocation.json"
    if backup.exists() and backup.read_text() != data["manifest"]:
        raise JWSTReduxError(f"Backup collision: {backup}")
    if not backup.exists():
        backup.write_text(data["manifest"])
    atomic_json(new / "manifest.json", json.loads(rebased))
    atomic_json(new / DESCRIPTOR, data["metadata"])
    data["status"] = "complete"
    atomic_json(journal, data)


def migrate(root: Path, *, adopt: bool = False) -> tuple[MigrationItem, ...]:
    """Explicit authorization boundary. Rerun the same action to recover interruption."""
    root = root.expanduser().resolve()
    journals = root / JOURNAL
    if journals.exists():
        for journal in sorted(journals.glob("*.json")):
            pending = read_json(journal)
            if pending["status"] not in {"complete", "cancelled"}:
                if adopt:
                    if not Path(pending["old"]).is_dir() or Path(pending["new"]).exists():
                        raise JWSTReduxError(
                            "Finish pending relocation with --apply before adoption"
                        )
                    # An exclusive-rename failure left the complete source in place.
                    # Explicit adoption can cancel this unstarted move without deleting its audit.
                    pending["status"] = "cancelled"
                    atomic_json(journal, pending)
                else:
                    _finish(journal)
    items = preview(root)
    if not adopt and any(i.issues for i in items):
        raise JWSTReduxError("Migration preview has blocked workspaces; no new moves started")
    for item in items:
        if item.metadata is None:
            raise JWSTReduxError(f"Cannot validate workspace identity: {item.source}")
        if adopt:
            descriptor = item.source / DESCRIPTOR
            if not descriptor.exists():
                atomic_json(descriptor, item.metadata)
            continue
        if item.source == item.destination:
            continue
        for path in item.source.rglob("*"):
            if path.is_symlink():
                raise JWSTReduxError(f"Symlink requires in-place adoption: {path}")
            if path.name.endswith("_asn.json"):
                document = read_json(path)
                if any(
                    Path(m["expname"]).is_absolute()
                    for p in document.get("products", [])
                    for m in p.get("members", [])
                ):
                    raise JWSTReduxError(
                        f"Absolute association member requires in-place adoption: {path}"
                    )
        data = read_json(item.source / "manifest.json")
        # Check historical evidence before recording today's byte-transfer inventory.
        from .provenance import ManifestStore

        known = ManifestStore._file_records(data)
        for record in known:
            if Path(record["path"]).is_file() and not file_matches(record, known):
                raise JWSTReduxError(f"Historical file identity does not verify: {record['path']}")
        files = {
            str(p.relative_to(item.source)): checksum(p)
            for p in item.source.rglob("*")
            if p.is_file()
        }
        if DESCRIPTOR in files:
            files.pop(DESCRIPTOR)  # Descriptor is bookkeeping, replaced at completion.
        journal_data = {
            "schema_version": 1,
            "status": "prepared",
            "old": str(item.source),
            "new": str(item.destination),
            "metadata": item.metadata,
            "manifest": (item.source / "manifest.json").read_text(),
            "files": files,
        }
        journals.mkdir(exist_ok=True)
        journal = journals / (item.metadata["reduction_id"] + ".json")
        attempt = 2
        while journal.exists():
            if read_json(journal)["status"] not in {"complete", "cancelled"}:
                raise JWSTReduxError(f"Journal is still pending: {journal}")
            journal = journals / f"{item.metadata['reduction_id']}-attempt{attempt}.json"
            attempt += 1
        atomic_json(journal, journal_data)
        _finish(journal)
    return items
