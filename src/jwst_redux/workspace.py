"""Filesystem layout and workspace helpers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import ExposureSelectionConfig, WriteConfig
from .exceptions import JWSTReduxError
from .models import Exposure, ReductionGroup, SelectedExposure, SelectedProduct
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
    resolve_path,
    same_assignment,
)


@dataclass(frozen=True)
class Workspace:
    root: Path
    metadata: dict | None = field(default=None, compare=False)

    @classmethod
    def for_selection(cls, output_root: Path, selection: ExposureSelectionConfig) -> Workspace:
        """Return the isolated workspace for one explicit selected exposure."""
        matches = [
            path.parent
            for path in manifest_paths(output_root)
            if _manifest_matches_selection(path, selection)
        ]
        if len(matches) > 1:
            raise JWSTReduxError(f"Ambiguous existing exposure workspaces: {matches}")
        return cls(matches[0] if matches else output_root / selection.workspace_name)

    @classmethod
    def existing_for_selection(
        cls, output_root: Path, selection: ExposureSelectionConfig
    ) -> Workspace:
        """Locate an existing isolated workspace or a matching pre-isolation workspace.

        The fallback is limited to already-created local workspaces whose manifest
        identifies the same complete selection. It preserves resume and QA access
        for validated pre-isolation reductions without mixing visits.
        """
        matches = [
            path.parent
            for path in manifest_paths(output_root)
            if _manifest_matches_selection(path, selection)
        ]
        if len(matches) > 1:
            raise JWSTReduxError(f"Ambiguous existing exposure workspaces: {matches}")
        if matches:
            return cls(matches[0])
        isolated = cls.for_selection(output_root, selection)
        if isolated.manifest.is_file() or isolated.root.exists():
            return isolated
        legacy = cls(output_root)
        if legacy.manifest.is_file() and _manifest_matches_selection(legacy.manifest, selection):
            return legacy
        return isolated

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
        assigned = resolve_path(root, identity, proposed)
        metadata = {
            "schema_version": 1,
            "identity": identity,
            "reduction_id": identity_key(identity),
            "proposed_path": str(proposed),
        }
        if (assigned / DESCRIPTOR).is_file():
            recorded = read_json(assigned / DESCRIPTOR)
            return cls(assigned, {**recorded, "identity": identity})
        if exposure:
            selection = ExposureSelectionConfig(
                exposure.program_id,
                exposure.observation_id,
                exposure.visit_number,
                exposure.exposure_id,
                detector=detector,
            )
            legacy = cls.existing_for_selection(root, selection)
            if legacy.manifest.is_file():
                descriptor = legacy.root / DESCRIPTOR
                if descriptor.exists() and not same_assignment(
                    read_json(descriptor).get("identity", {}), identity
                ):
                    raise JWSTReduxError(
                        f"Existing exposure has incompatible workspace metadata: {legacy.root}"
                    )
                if descriptor.exists():
                    metadata = {**read_json(descriptor), "identity": identity}
                return cls(legacy.root, metadata)
        else:
            matches = []
            for path in manifest_paths(root):
                if (path.parent / DESCRIPTOR).is_file():
                    continue
                for entry in reversed(read_json(path).get("runs", [])):
                    old = entry.get("compatibility", {})
                    if (
                        entry.get("operation") == "group"
                        and set(entry.get("exposure_identifiers", [])) <= set(identity["exposures"])
                        and {native_sequence(i) for i in entry.get("exposure_identifiers", [])}
                        == {native_sequence(i) for i in identity["exposures"]}
                        and {k: v for k, v in old.items() if k != "target_name"}
                        == identity["compatibility"]
                        and {p.get("filename", "") for p in entry.get("archive_inputs", [])}
                        <= set(identity["products"])
                    ):
                        # The historical 0.0 fill value needs the existing FITS-header
                        # proof, rather than treating it as a target alias.
                        if (
                            old.get("target_name") == "0.0"
                            and dict(group.compatibility).get("target_name") != "0.0"
                        ):
                            from .group_workflow import group_workspace_id

                            if path.parent.name != group_workspace_id(group, root):
                                continue
                        matches.append(path.parent)
                        break
            if len(matches) > 1:
                raise JWSTReduxError(f"Ambiguous legacy groups: {matches}")
            if matches:
                return cls(matches[0], metadata)
        return cls(assigned, metadata)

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
                read_json(descriptor).get("identity", {}), self.metadata["identity"]
            ):
                raise JWSTReduxError(f"Workspace identity collision: {self.root}")
            self.root.mkdir(parents=True, exist_ok=True)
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
            path.mkdir(parents=True, exist_ok=True)


def _manifest_matches_selection(path: Path, selection: ExposureSelectionConfig) -> bool:
    """Return whether a legacy manifest contains the complete selected exposure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    entries = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return False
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
    from .group_workflow import group_workspace_id

    workspace = Workspace.planned(config.discovery.output_root, group)
    metadata = dict(workspace.metadata)
    group_id = metadata.get("group_id")
    if workspace.manifest.is_file():
        entries = read_json(workspace.manifest).get("runs", [])
        recorded = next((e for e in reversed(entries) if e.get("operation") == "group"), {})
        group_id = recorded.get("group_id", group_id)
    group_id = group_id or identity_key(metadata["identity"])
    metadata["group_id"] = group_id
    if workspace.manifest.is_file():
        metadata["provenance_compatibility"] = recorded.get("compatibility")
        metadata["scientific_target"] = recorded.get("scientific_target")
    workspace = Workspace(workspace.root, metadata)
    alias = (
        "0.0"
        if group_id == group_workspace_id(group, config.discovery.output_root.resolve())
        and group_id != group_workspace_id(group)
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
    workspace = Workspace.planned(
        config.discovery.output_root, group, exposure, config.selection.detector
    )
    metadata = dict(workspace.metadata)
    if workspace.manifest.is_file():
        entries = read_json(workspace.manifest).get("runs", [])
        recorded = next(
            (e for e in entries if e.get("exposure_identifier") == exposure.exposure_id), {}
        )
        metadata["scientific_target"] = recorded.get("scientific_target")
    return Workspace(workspace.root, metadata).bind(config)
