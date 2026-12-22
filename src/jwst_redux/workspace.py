"""Filesystem layout and workspace helpers."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import ExposureSelectionConfig, WriteConfig
from .exceptions import JWSTReduxError
from .models import Exposure, ReductionGroup, SelectedExposure, SelectedProduct
from .workspace_paths import (
    DESCRIPTOR,
    atomic_json,
    check_path,
    identity_for,
    identity_key,
    manifest_paths,
    proposal_for_root,
    read_descriptor,
    read_json,
    relative_path,
    same_assignment,
    validate_proposal,
    workspace_files,
)
from .workspace_records import check_location, claims, manifest_data, relevant, validate_history


@dataclass(frozen=True)
class Workspace:
    root: Path
    metadata: dict | None = field(default=None, compare=False)

    @classmethod
    def for_selection(cls, output_root: Path, selection: ExposureSelectionConfig) -> Workspace:
        """Return the isolated workspace for one explicit selected exposure."""
        return cls.existing_for_selection(output_root, selection)

    @classmethod
    def existing_for_selection(
        cls, output_root: Path, selection: ExposureSelectionConfig
    ) -> Workspace:
        """Resolve an exact selector for local QA, including pre-isolation manifests."""
        matches = []
        for path in manifest_paths(output_root):
            if not relevant(path, {selection.exposure_id}):
                continue
            check_path(output_root, path)
            if _manifest_matches_selection(path, selection):
                matches.append(path.parent)
        if len(matches) > 1:
            raise JWSTReduxError(f"Ambiguous existing exposure workspaces: {matches}")
        return cls(matches[0] if matches else output_root / selection.workspace_name)

    @classmethod
    def for_config(cls, config: WriteConfig) -> Workspace:
        if config.workspace_path is not None:
            return cls(config.workspace_path, config.workspace_metadata)
        if config.group_id:
            root = config.discovery.output_root.resolve()
            matches = [
                p.parent
                for p in manifest_paths(root)
                if any(e.get("group_id") == config.group_id for e in read_json(p).get("runs", []))
            ]
            if len(matches) > 1:
                raise JWSTReduxError(f"Ambiguous group workspaces: {matches}")
            return cls(matches[0] if matches else root / "groups" / config.group_id)
        return cls.existing_for_selection(config.discovery.output_root.resolve(), config.selection)

    @classmethod
    def planned(
        cls,
        output_root: Path,
        group: ReductionGroup,
        exposure: Exposure | None = None,
        detector: str | None = None,
    ) -> Workspace:
        """Resolve a stable assignment or validated legacy workspace without writes."""
        identity = identity_for(group, exposure, detector)
        root = output_root.resolve()
        proposed = proposal_for_root(root, relative_path(group, exposure, detector))
        validate_history({"runs": []}, identity, root)
        exposures = set(identity["exposures"])
        members = (exposure,) if exposure else group.exposures
        aliases = {
            e.exposure_id: {
                key: value
                for key, raw in (
                    ("targprop", e.metadata.get("targprop")),
                    ("targname", e.metadata.get("targname")),
                    ("target_name", e.target_name),
                )
                if isinstance(raw, str) and (value := raw.strip())
            }
            for e in members
        }
        metadata = {
            "schema_version": 1,
            "identity": identity,
            "reduction_id": identity_key(identity),
            "proposed_path": str(proposed),
            "target_aliases": aliases,
        }
        matches = []
        directories = {p.parent for p in manifest_paths(root) + workspace_files(root, DESCRIPTOR)}
        for directory in sorted(directories):
            path = directory / "manifest.json"
            if not relevant(path, exposures):
                continue
            check_location(root, directory)
            descriptor = directory / DESCRIPTOR
            recorded = read_descriptor(descriptor) if descriptor.is_file() else {}
            if recorded:
                validate_proposal(root, recorded)
                before = recorded["identity"]
                if before.get("detector") != detector or not exposures.intersection(
                    before["exposures"]
                ):
                    continue
                if not same_assignment(before, identity):
                    raise JWSTReduxError(
                        f"Incompatible or incomplete workspace identity: {directory}"
                    )
            data = manifest_data(path) if path.is_file() else {"runs": []}
            if not recorded and not claims(data["runs"], exposures, detector):
                continue
            validate_history(
                data, recorded.get("identity", identity), directory, recorded.get("group_id")
            )
            latest = next(
                (e for e in reversed(data["runs"]) if e.get("operation") == "group"), None
            )
            if latest:
                if not latest.get("group_id"):
                    raise JWSTReduxError(f"Missing legacy group ID: {directory}")
                if (
                    latest["compatibility"].get("target_name") == "0.0"
                    and dict(group.compatibility).get("target_name") != "0.0"
                ):
                    from .group_workflow import verify_masked_target

                    verify_masked_target(directory, group, latest)
            matches.append((directory, recorded))
        if len(matches) > 1:
            raise JWSTReduxError(
                f"Multiple workspaces claim the same identity: {[m[0] for m in matches]}"
            )
        if matches:
            directory, recorded = matches[0]
            return cls(
                directory,
                {
                    **recorded,
                    **metadata,
                    "proposed_path": recorded.get("proposed_path", str(proposed)),
                },
            )
        destination = root / proposed
        check_path(root, destination)
        if destination.exists():
            raise JWSTReduxError(f"Workspace collision; refusing to merge: {destination}")
        return cls(destination, metadata)

    def bind(self, config: WriteConfig, *, group_id: str | None = None) -> WriteConfig:
        return replace(
            config,
            workspace_path=self.root,
            workspace_metadata=self.metadata,
            group_id=group_id if group_id is not None else config.group_id,
        )

    @property
    def raw(self) -> Path:
        return self.root / "raw"

    @property
    def stage1(self) -> Path:
        return self.root / "stage1"

    @property
    def stage2(self) -> Path:
        return self.root / "stage2"

    @property
    def stage3(self) -> Path:
        return self.root / "stage3"

    @property
    def associations(self) -> Path:
        """Official JWST association files generated for local pipeline runs."""
        return self.stage3 / "associations"

    def qa(self, stage: str) -> Path:
        """Return the derived QA directory for one calibrated pipeline stage."""
        if stage not in {"stage1", "stage2", "stage3"}:
            raise ValueError(f"Unsupported QA stage: {stage}")
        return getattr(self, stage) / "qa"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def manifest(self) -> Path:
        return self.root / "manifest.json"

    def create(self) -> None:
        if self.root.resolve() != self.root.absolute():
            raise JWSTReduxError(f"Symlink in workspace path: {self.root}")
        check_location(self.root, self.root)
        for parent in (self.root, *self.root.parents):
            for journal in (parent / ".workspace-migrations").glob("*.json"):
                pending = read_json(journal)
                if pending.get("status") not in {"complete", "cancelled"} and str(self.root) in {
                    pending.get("old"),
                    pending.get("new"),
                }:
                    raise JWSTReduxError(
                        f"Workspace migration is pending; rerun migrate-workspaces --apply: {journal}"
                    )
        if self.metadata:
            descriptor = self.root / DESCRIPTOR
            if descriptor.exists() and not same_assignment(
                read_descriptor(descriptor)["identity"], self.metadata["identity"]
            ):
                raise JWSTReduxError(f"Workspace identity collision: {self.root}")
            if not descriptor.exists():
                if self.manifest.exists():
                    data = manifest_data(self.manifest)
                    identity = self.metadata["identity"]
                    if not claims(data["runs"], set(identity["exposures"]), identity["detector"]):
                        raise JWSTReduxError(f"Workspace collision: {self.root}")
                    validate_history(data, identity, self.root, self.metadata.get("group_id"))
                else:
                    try:
                        self.root.mkdir(parents=True, exist_ok=False)
                    except FileExistsError as error:
                        raise JWSTReduxError(f"Workspace collision: {self.root}") from error
            if not descriptor.exists() or read_descriptor(descriptor) != self.metadata:
                atomic_json(descriptor, self.metadata)
        for path in (
            self.root,
            self.raw,
            self.stage1,
            self.stage2,
            self.stage3,
            self.associations,
            self.qa("stage1"),
            self.qa("stage2"),
            self.qa("stage3"),
            self.logs,
        ):
            check_path(self.root, path)
            path.mkdir(parents=True, exist_ok=True)


def _manifest_matches_selection(path: Path, selection: ExposureSelectionConfig) -> bool:
    """Return whether a legacy manifest contains the complete selected exposure."""
    entries = read_json(path).get("runs", [])
    identity = {
        "program_id": selection.program_id,
        "observation_id": selection.observation_id,
        "visit_number": selection.visit_number,
    }
    expected_detector = selection.detector
    return any(
        isinstance(entry, dict)
        and entry.get("exposure_identifier") == selection.exposure_id
        and entry.get("scientific_dataset") == identity
        and (
            expected_detector is None
            or entry.get("selection", {}).get("detector") == expected_detector
        )
        for entry in entries
    )


def bind_group(config: WriteConfig, group: ReductionGroup) -> WriteConfig:
    """Keep historical provenance IDs while resolving the physical location separately."""
    workspace = Workspace.planned(config.discovery.output_root, group)
    metadata = dict(workspace.metadata)
    group_id = metadata.get("group_id")
    if workspace.manifest.is_file():
        entries = read_json(workspace.manifest).get("runs", [])
        recorded = next((e for e in reversed(entries) if e.get("operation") == "group"), {})
        group_id = recorded.get("group_id", group_id)
    group_id = group_id or identity_key(metadata["identity"])
    metadata["group_id"] = group_id
    if workspace.manifest.is_file() and recorded:
        metadata["provenance_compatibility"] = recorded.get("compatibility")
        metadata["scientific_target"] = recorded.get("scientific_target")
    workspace = Workspace(workspace.root, metadata)
    alias = (
        "0.0"
        if (metadata.get("provenance_compatibility") or {}).get("target_name") == "0.0"
        else None
    )
    return replace(workspace.bind(config, group_id=group_id), resume_target_alias=alias)


def bind_exposure(config: WriteConfig, selected: SelectedExposure | SelectedProduct) -> WriteConfig:
    """Resolve metadata-based locations after discovery for explicit selections."""
    if config.group_id:
        return config
    exposure = selected.exposure
    # Use the established compatibility builder for the complete dataset so the
    # descriptor agrees between explicit and batch entry points.
    from .planning.associations import build_compatible_groups

    groups = [
        g
        for g in build_compatible_groups(selected.dataset)
        if any(e.exposure_id == exposure.exposure_id for e in g.exposures)
        and (
            config.selection.detector is None
            or dict(g.compatibility).get("detector") == config.selection.detector
        )
    ]
    if len(groups) != 1:
        raise JWSTReduxError("Selection must resolve to one workspace branch")
    group: ReductionGroup = groups[0]
    from .modes import observing_mode_for

    if observing_mode_for(exposure).execution_scope == "group":
        return bind_group(config, group)
    detector = dict(group.compatibility).get("detector")
    workspace = Workspace.planned(config.discovery.output_root, group, exposure, detector)
    metadata = dict(workspace.metadata)
    if workspace.manifest.is_file():
        entries = read_json(workspace.manifest).get("runs", [])
        recorded = next(
            (e for e in entries if e.get("exposure_identifier") == exposure.exposure_id), {}
        )
        if recorded:
            metadata["scientific_target"] = recorded.get("scientific_target")
    return Workspace(workspace.root, metadata).bind(config)
