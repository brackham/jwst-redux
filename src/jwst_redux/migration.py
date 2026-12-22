"""Explicit, local-only workspace relocation with a recoverable per-workspace journal.

Only manifests are rebased; FITS, associations and logs remain byte-for-byte
unchanged. In-place adoption is available when relocation is inappropriate.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from .exceptions import JWSTReduxError
from .file_identity import checksum, file_matches
from .mast.products import product_detector
from .models import Exposure, Product, ReductionGroup
from .modes import observing_mode_for
from .planning.associations import _compatibility_key, _product_branches
from .workspace_paths import (
    DESCRIPTOR,
    atomic_json,
    atomic_write,
    check_path,
    identity_for,
    identity_key,
    manifest_paths,
    native_sequence,
    offline,
    proposal_for_root,
    read_descriptor,
    read_json,
    relative_path,
    require_local,
    validate_proposal,
    workspace_files,
)
from .workspace_records import check_location, manifest_data, validate_history

JOURNAL = ".workspace-migrations"
BACKUP = ".manifest-before-relocation.json"


@dataclass(frozen=True)
class MigrationItem:
    source: Path
    destination: Path | None
    metadata: dict | None
    issues: tuple[str, ...] = ()

    file_count: int = 0
    cloud_only: int = 0
    can_adopt: bool = False

    def record(self, operation: str | None = None):
        return {
            "old_path": str(self.source),
            "new_path": str(self.destination) if self.destination else None,
            "issues": list(self.issues),
            "identity": self.metadata["identity"] if self.metadata else None,
            "group_id": self.metadata.get("group_id") if self.metadata else None,
            "file_count": self.file_count,
            "cloud_only_files": self.cloud_only,
            "can_adopt": self.can_adopt,
            "operation": operation
            or (
                "blocked"
                if self.issues
                else "already assigned"
                if self.source == self.destination
                else "rename directory; rebase manifest; retain original manifest"
            ),
        }


def _from_manifest(path: Path, data: dict):
    """Reconstruct the same assignment as planning, using only local evidence."""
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
    if len({item["filename"] for item in inputs}) != len(inputs):
        raise JWSTReduxError("Duplicate archive inputs")
    header = {}
    if not groups:
        raw_paths = [path.parent / "raw" / item["filename"] for item in inputs]
        for raw in raw_paths:
            if raw.parent != path.parent / "raw":
                raise JWSTReduxError(f"Unsafe raw path: {raw}")
            check_path(path.parent, raw)
        from astropy.io import fits

        for raw in raw_paths:
            if not raw.is_file() or _offline(raw):
                continue
            require_local(raw)
            header = fits.getheader(raw, 0)
            break
        if not header:
            raise JWSTReduxError("No local raw header available to establish exposure metadata")
        for card, field in (
            ("INSTRUME", "instrument"),
            ("EXP_TYPE", "exposure_type"),
            ("GRATING", "grating"),
            ("FILTER", "filter"),
            ("SUBARRAY", "subarray"),
            ("PROGRAM", "program_id"),
            ("OBSERVTN", "observation_id"),
            ("VISIT", "visit_number"),
        ):
            if card in header:
                value = str(header[card]).strip()
                if compatible.get(field) not in (None, value):
                    raise JWSTReduxError(f"FITS/provenance mismatch: {card}")
                compatible[field] = value
        if detector and header.get("DETECTOR", detector) != detector:
            raise JWSTReduxError("FITS detector differs from selected detector")
        compatible["target_name"] = entry.get("scientific_target")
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
                is_tso=header.get("TSOVISIT", False) if groups else header.get("TSOVISIT"),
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
        if not item["uri"] or item["uri"].rsplit("/", 1)[-1] != item["filename"]:
            raise JWSTReduxError("Archive URI conflicts with filename")
        products.append(
            Product(
                item["uri"],
                item["filename"],
                exposure_id=matches[0],
                detector=product_detector({}, item["filename"]),
            )
        )
    if {p.exposure_id for p in products} != set(ids):
        raise JWSTReduxError("Archive inputs do not cover the recorded exposures")
    mode = observing_mode_for(exposures[0])
    if (mode.execution_scope == "group") != bool(groups) or bool(
        detector
    ) != mode.detector_branches:
        raise JWSTReduxError("Incompatible workspace scope or detector")
    canonical = dict(_compatibility_key(exposures[0], detector))
    if groups:
        if compatible != canonical:
            raise JWSTReduxError("Incomplete or inconsistent group compatibility")
        for exposure in exposures:
            children = tuple(p for p in products if p.exposure_id == exposure.exposure_id)
            if _product_branches(replace(exposure, products=children))[0][1] != children:
                raise JWSTReduxError("Incompatible group detector membership")
    else:
        compatible = canonical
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


def _offline(path: Path) -> bool:
    return offline(path.lstat())


def _tree(source: Path, destination: Path) -> tuple[dict[str, Path], list[str], int]:
    """Inventory names and availability without reading file contents or following links."""
    files = {}
    issues = []
    offline = 0
    limit = os.pathconf(source, "PC_PATH_MAX")

    def fail(error):
        raise error

    for base, directories, names in os.walk(source, onerror=fail):
        for name in directories + names:
            path = Path(base) / name
            mode = path.lstat().st_mode
            relative = path.relative_to(source)
            if stat.S_ISLNK(mode):
                issues.append(f"Symlink requires in-place adoption: {relative}")
            elif stat.S_ISREG(mode):
                files[str(relative)] = path
                offline += _offline(path)
                if name.endswith((".lock", ".part")):
                    issues.append(f"Possible active writer or partial transfer: {relative}")
            elif not stat.S_ISDIR(mode):
                issues.append(f"Not a regular file or directory: {relative}")
            if limit > 0 and len(os.fsencode(destination / relative)) >= limit:
                issues.append(f"Destination path too long: {relative}")
    if offline:
        issues.append(f"{offline} cloud-only files; make available offline before relocation")
    return files, issues, offline


def _destination(root: Path, metadata: dict) -> Path:
    validate_proposal(root, metadata)
    proposed = Path(metadata["proposed_path"])
    if proposed.is_absolute() or ".." in proposed.parts or len(proposed.parts) not in (5, 6):
        raise JWSTReduxError(f"Unsafe proposed workspace path: {proposed}")
    destination = root / proposed
    check_path(root, destination)
    for part in proposed.parts:
        if not re.fullmatch("[a-z0-9-]+", part):
            raise JWSTReduxError(f"Invalid workspace path component: {part}")
        if root.is_dir() and any(
            p.name.casefold() == part and p.name != part for p in root.iterdir()
        ):
            raise JWSTReduxError(f"Case-insensitive destination collision: {root / part}")
        if root.exists() and not root.is_dir():
            raise JWSTReduxError(f"Workspace parent is not a directory: {root}")
        root /= part
    return destination


def _associations(data: dict):
    for entry in data["runs"]:
        if entry.get("association"):
            yield entry["association"]
        yield from entry.get("associations", [])


def _inspect(root: Path, path: Path) -> MigrationItem:
    source = path.parent
    check_location(root, source)
    data = manifest_data(path)
    descriptor = source / DESCRIPTOR
    if descriptor.exists():
        metadata = read_descriptor(descriptor)
    else:
        proposed, metadata = _from_manifest(path, data)
        metadata["proposed_path"] = str(proposal_for_root(root, proposed))
    destination = _destination(root, metadata)
    if (
        source != destination
        and source != root
        and not (
            source.parent == root / "groups"
            or source.parent == root
            and source.name.startswith("go-")
            and "-exposure-" in source.name
        )
    ):
        raise JWSTReduxError("Unrecognized source layout; refusing to move a shared directory")
    validate_history(data, metadata["identity"], source, metadata.get("group_id"))
    if source == root:
        return MigrationItem(
            source,
            destination,
            metadata,
            ("Output root itself can only be adopted",),
            can_adopt=True,
        )
    files, issues, offline = _tree(source, destination)
    if destination != source:
        if destination.exists():
            issues.append("Destination already exists; no overwrite or merge is permitted")
        if BACKUP in files:
            issues.append("Backup collision")
        # A skipped endpoint may postdate the receipt that removed its inputs.
        # Only the named receipt can excuse a previously deleted dependency.
        upstream = {"stage1": (), "stage2": ("stage1",), "stage3": ("stage1", "stage2")}
        receipts = {
            row["run_id"]: {
                name
                for name in row.get("deleted_paths", [])
                if Path(name).suffix == ".fits"
                and any(
                    Path(name).is_relative_to(source / stage) for stage in upstream[row["endpoint"]]
                )
            }
            for row in data["runs"]
            if row.get("operation") == "retention" and row.get("retention_policy") == "final"
        }
        deleted = set()
        for e in reversed(data["runs"]):
            if e.get("operation") == "retention":
                deleted.update(receipts.get(e["run_id"], ()))
            if e.get("status") not in {"success", "skipped"} or e.get("operation") not in {
                "stage1",
                "stage2",
                "stage3",
                "group",
                "download",
            }:
                continue
            required = [r["path"] for r in e.get("outputs", [])]
            if e.get("input_path") and not (
                e["status"] == "skipped"
                and e["input_path"] in receipts.get(e.get("retention_run_id"), ())
            ):
                required.append(e["input_path"])
            for name in required:
                if name not in deleted and not Path(name).is_file():
                    issues.append(f"Missing retained input or output: {name}")
            if e.get("operation") == "group" and e.get("endpoint_run_id"):
                endpoint = next(
                    (r for r in data["runs"] if r.get("run_id") == e["endpoint_run_id"]), {}
                )
                if endpoint.get("operation") != "stage3" or endpoint.get("status") != "success":
                    issues.append("Group does not reference a successful Stage 3 run")
        for record in _associations(data):
            asn = Path(record["path"])
            check_path(source, asn)
            if not asn.is_file():
                issues.append(f"Missing association: {asn}")
            for member in record.get("members", []):
                name = Path(member["expname"])
                if name.is_absolute() or not (asn.parent / name).resolve().is_relative_to(source):
                    issues.append(f"Absolute or external association member: {name}")
    return MigrationItem(
        source, destination, metadata, tuple(dict.fromkeys(issues)), len(files), offline, True
    )


def _root(root: Path) -> Path:
    root = root.expanduser()
    if root.is_symlink() or not root.is_dir():
        raise JWSTReduxError(f"Workspace root is not a local directory: {root}")
    root = root.resolve()
    check_path(root, root / JOURNAL)
    return root


def preview(root: Path) -> tuple[MigrationItem, ...]:
    """Inspect local metadata without opening associations or hashing science files."""
    root = _root(root)
    paths = set(manifest_paths(root))
    paths.update(p.parent / "manifest.json" for p in workspace_files(root, DESCRIPTOR))
    paths.update(p / "manifest.json" for p in (root / "groups").glob("*") if p.is_dir())
    paths.update(p / "manifest.json" for p in root.glob("go-*-exposure-*") if p.is_dir())
    items = []
    for path in sorted(paths):
        try:
            items.append(_inspect(root, path))
        except (
            JWSTReduxError,
            KeyError,
            TypeError,
            ValueError,
            OSError,
            AttributeError,
            IndexError,
        ) as error:
            items.append(MigrationItem(path.parent, None, None, (str(error),)))
    pending = {}
    for journal in sorted((root / JOURNAL).glob("*.json")):
        data = read_json(journal)
        if data["status"] == "prepared":
            pending[Path(data["old"])] = Path(data["new"])
    for old, new in pending.items():
        items = [i for i in items if i.source not in (old, new)]
        items.append(MigrationItem(old, new, None, ("Pending relocation; retry --apply",)))
    result = []
    for item in items:
        issues = list(item.issues)
        if item.metadata:
            identity = item.metadata["identity"]
            for other in items:
                if other is item or not other.metadata:
                    continue
                before = other.metadata["identity"]
                if item.destination == other.destination:
                    issues.append("Multiple sources propose the same destination")
                if identity["detector"] == before["detector"] and set(
                    identity["exposures"]
                ).intersection(before["exposures"]):
                    issues.append("Multiple sources claim the same exposure")
        collision = len(issues) > len(item.issues)
        result.append(
            replace(
                item,
                issues=tuple(dict.fromkeys(issues)),
                can_adopt=item.can_adopt and not collision,
            )
        )
    return tuple(result)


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


@contextmanager
def _exclusive(path: Path):
    """Coordinate migrations and respect advisory locks without creating lock files."""
    import fcntl

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise JWSTReduxError(f"Locked workspace or file: {path}") from error
        yield
    finally:
        os.close(fd)


def _inventory(source: Path, destination: Path) -> dict[str, str]:
    paths, issues, _ = _tree(source, destination)
    if issues:
        raise JWSTReduxError("; ".join(issues))
    inventory = {}
    for name, path in paths.items():
        require_local(path)
        with _exclusive(path):
            inventory[name] = checksum(path)
    return inventory


def _verify_associations(source: Path, data: dict, files: dict[str, str]) -> None:
    """Validate actual ASN bytes, roles and resolved local dependencies before any move."""
    from jwst.associations import load_asn

    records = {}
    archived = {}
    for record in _associations(data):
        path = Path(record["path"])
        check_path(source, path)
        records.setdefault(str(path.relative_to(source)), []).append(record)
        if origin := record.get("source"):
            filename = origin["filename"]
            if not filename or Path(filename).name != filename:
                raise JWSTReduxError("Invalid archived association filename")
            # The cache can contain a newer generation of the same archive name.
            archived[path.parent / "archive" / filename] = origin["content_sha256"]
    for path, digest in archived.items():
        if str(path.relative_to(source)) not in files or (
            hashlib.sha256(path.read_text().encode()).hexdigest() != digest
        ):
            raise JWSTReduxError(f"Archived association missing or changed: {path}")
    for name in set(records) | {n for n in files if n.endswith("_asn.json")}:
        path = source / name
        if name not in files:
            raise JWSTReduxError(f"Missing association: {path}")
        try:
            load_asn(path.read_text(), validate=True)
            document = read_json(path)
            members = [m for product in document["products"] for m in product["members"]]
            paths = [(path.parent / m["expname"]).resolve() for m in members]
        except Exception as error:
            raise JWSTReduxError(f"Invalid official association: {path}") from error
        if (
            not paths
            or any(Path(m["expname"]).is_absolute() for m in members)
            or any(not p.is_relative_to(source) for p in paths)
        ):
            raise JWSTReduxError(f"Absolute or external association member: {path}")
        for record in records.get(name, []):
            if (
                record["content_sha256"] != files[name]
                or record.get("members", members) != members
                or record.get("product_name") != document["products"][0]["name"]
            ):
                raise JWSTReduxError(f"Association content or membership changed: {path}")
            for field in ("member_files", "member_calints_paths"):
                if field in record:
                    expected = [
                        Path(r["path"] if isinstance(r, dict) else r) for r in record[field]
                    ]
                    if paths != expected:
                        raise JWSTReduxError(f"Association paths disagree with provenance: {path}")


def _verify_history(source: Path, data: dict, files: dict[str, str]) -> None:
    from .provenance import ManifestStore

    known = ManifestStore._file_records(data)
    # A filename can have multiple historical generations after explicit overwrite.
    # Verify the latest recorded generation against the *actual* transfer digest.
    seen = set()
    for record in known:
        path = Path(record["path"])
        check_path(source, path)
        name = str(path.relative_to(source))
        if name not in files or path in seen:
            continue
        seen.add(path)
        if not file_matches(record, known) or record.get("sha256", files[name]) != files[name]:
            raise JWSTReduxError(f"Historical file identity does not verify: {path}")
    _verify_associations(source, data, files)


def _journal_paths(root: Path, data: dict) -> tuple[Path, Path]:
    old, new = Path(data["old"]), Path(data["new"])
    check_path(root, old)
    metadata = data["metadata"]
    source_is_legacy = old.parent == root / "groups" or (
        old.parent == root and old.name.startswith("go-") and "-exposure-" in old.name
    )
    if (
        data.get("schema_version") != 1
        or not source_is_legacy
        or new != _destination(root, metadata)
        or metadata["reduction_id"] != identity_key(metadata["identity"])
        or hashlib.sha256(data["manifest"].encode()).hexdigest() != data["files"]["manifest.json"]
    ):
        raise JWSTReduxError("Invalid migration journal paths or identity")
    validate_history(
        json.loads(data["manifest"]), metadata["identity"], old, metadata.get("group_id")
    )
    return old, new


def _finish(journal: Path):
    data = read_json(journal)
    old, new = _journal_paths(journal.parent.parent, data)
    if old.exists() and new.exists():
        raise JWSTReduxError(f"Both migration paths exist; refusing to merge. Inspect {journal}")
    if old.exists():
        if _inventory(old, new) != data["files"]:
            raise JWSTReduxError(f"Workspace changed since migration preparation: {old}")
        new.parent.mkdir(parents=True, exist_ok=True)
        if old.stat().st_dev != new.parent.stat().st_dev:
            raise JWSTReduxError("Migration requires one filesystem; use in-place adoption")
        _rename_no_replace(old, new)
    if not new.is_dir():
        raise JWSTReduxError(f"Neither migration directory exists; restore from backup: {journal}")

    original = data["manifest"].encode()
    rebased = _rebase(json.loads(original), old, new)
    current = _inventory(new, new)
    expected = dict(data["files"])
    backup = new / BACKUP
    if BACKUP in current and current.pop(BACKUP) != expected["manifest.json"]:
        raise JWSTReduxError(f"Backup collision: {backup}")
    descriptor = new / DESCRIPTOR
    if DESCRIPTOR in current and read_descriptor(descriptor) == data["metadata"]:
        current.pop(DESCRIPTOR)
        expected.pop(DESCRIPTOR, None)
    if current.pop("manifest.json", None) != expected.pop("manifest.json") and (
        not backup.is_file() or read_json(new / "manifest.json") != rebased
    ):
        raise JWSTReduxError(f"Manifest changed during migration; inspect {journal}")
    if current != expected:
        raise JWSTReduxError(f"Relocated workspace changed; inspect {journal}")
    if not backup.exists():
        atomic_write(backup, original)
    atomic_json(new / "manifest.json", rebased)
    if not descriptor.exists():
        atomic_json(descriptor, data["metadata"])
    data["status"] = "complete"
    atomic_json(journal, data)


def migrate(root: Path, *, adopt: bool = False) -> tuple[MigrationItem, ...]:
    """Explicit authorization boundary. Rerun the same action to recover interruption."""
    root = _root(root)
    with _exclusive(root):
        return _migrate_locked(root, adopt)


def _migrate_locked(root: Path, adopt: bool) -> tuple[MigrationItem, ...]:
    journals = root / JOURNAL
    for journal in sorted(journals.glob("*.json")):
        pending = read_json(journal)
        if pending["status"] in {"complete", "cancelled"}:
            continue
        if pending["status"] != "prepared":
            raise JWSTReduxError(f"Unknown journal status: {journal}")
        old, new = _journal_paths(root, pending)
        if adopt:
            if not old.is_dir() or new.exists() or _inventory(old, new) != pending["files"]:
                raise JWSTReduxError("Finish pending relocation with --apply before adoption")
            pending["status"] = "cancelled"
            atomic_json(journal, pending)
        else:
            _finish(journal)
    items = preview(root)
    for item in items:
        if (adopt and not item.can_adopt) or (not adopt and item.issues):
            raise JWSTReduxError(f"Migration blocked for {item.source}: " + "; ".join(item.issues))
    for item in items:
        source = item.source
        if adopt:
            descriptor = source / DESCRIPTOR
            with _exclusive(source / "manifest.json"):
                if not descriptor.exists():
                    atomic_json(descriptor, item.metadata)
            continue
        if source == item.destination:
            continue
        manifest = source / "manifest.json"
        original = manifest.read_bytes().decode("utf-8")
        files = _inventory(source, item.destination)
        if (
            files["manifest.json"] != hashlib.sha256(original.encode()).hexdigest()
            or _inspect(root, manifest) != item
        ):
            raise JWSTReduxError(f"Workspace changed during migration preview: {source}")
        _verify_history(source, json.loads(original), files)
        journal_data = {
            "schema_version": 1,
            "status": "prepared",
            "old": str(source),
            "new": str(item.destination),
            "metadata": item.metadata,
            "manifest": original,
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
