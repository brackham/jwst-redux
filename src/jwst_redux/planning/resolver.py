"""Resolve normalized metadata into the appropriate official JWST pipeline path."""

from __future__ import annotations

from os.path import commonpath
from pathlib import Path

from ..config import DiscoveryConfig
from ..exceptions import PlanningError
from ..models import (
    DatasetPlan,
    PipelineStage,
    ReductionGroup,
    ReductionPlan,
    ScienceDataset,
)
from ..modes import observing_mode_for
from ..pipeline.stages import pipeline_path_for
from ..progress import Activity, counted, report
from ..workspace import Workspace
from .associations import build_compatible_groups


def make_reduction_plans(
    config: DiscoveryConfig,
    datasets: tuple[ScienceDataset, ...],
) -> tuple[DatasetPlan, ...]:
    """Create dataset-level plans containing compatible exposure branches."""
    plans = []
    assigned = set()
    report(Activity("Constructing reduction plans", counted(len(datasets), "dataset")))
    for index, dataset in enumerate(datasets, 1):
        position = f"Dataset {index}/{len(datasets)}"
        report(Activity("Resolving compatible groups", position))
        groups = build_compatible_groups(dataset)
        reductions = []
        for number, group in enumerate(groups, 1):
            report(Activity("Resolving workspaces", f"{position}, group {number}/{len(groups)}"))
            reductions.append(_plan_group(config, group))
        plans.append(DatasetPlan(dataset=dataset, reductions=tuple(reductions)))
        for reduction in plans[-1].reductions:
            for directory in reduction.stages[0].output_dirs:
                if directory in assigned:
                    raise PlanningError(f"Planned workspace collision: {directory.parent}")
                assigned.add(directory)
    report(Activity("Preparing reduction plan", counted(len(plans), "dataset")))
    return tuple(plans)


def _plan_group(config: DiscoveryConfig, group: ReductionGroup) -> ReductionPlan:
    paths = tuple(pipeline_path_for(exposure) for exposure in group.exposures)
    classes = paths[0].classes
    mode = observing_mode_for(group.exposures[0])
    if any(path.classes != classes for path in paths[1:]):
        raise PlanningError(f"Group {group.group_id} contains incompatible pipeline paths.")

    detector = dict(group.compatibility).get("detector")
    if mode.execution_scope == "group":
        workspace = Workspace.planned(config.output_root, group)
        workspaces = {e.exposure_id: workspace for e in group.exposures}
    else:
        workspaces = {
            e.exposure_id: Workspace.planned(config.output_root, group, e, detector)
            for e in group.exposures
        }
    roots = tuple(dict.fromkeys(w.root for w in workspaces.values()))
    common_root = Path(commonpath(roots))
    raw_inputs = tuple(workspaces[p.exposure_id].raw / p.filename for p in group.products)
    rateints_inputs = tuple(
        workspaces[p.exposure_id].stage1
        / _replace_suffix(p.filename, "_uncal", mode.stage2_input_suffix)
        for p in group.products
    )
    calints_inputs = tuple(
        workspaces[p.exposure_id].stage2
        / _replace_suffix(p.filename, "_uncal", mode.stage3_input_suffix)
        for p in group.products
    )
    stages = [
        PipelineStage(
            name="Detector1Pipeline",
            inputs=raw_inputs,
            output_dir=common_root / "stage1",
            output_dirs=tuple(root / "stage1" for root in roots),
            input_suffix="_uncal",
            output_suffixes=("_rate", "_rateints") if mode.is_tso else ("_rate",),
        ),
    ]
    if "Spec2Pipeline" in classes:
        stages.append(
            PipelineStage(
                name="Spec2Pipeline",
                inputs=rateints_inputs,
                output_dir=common_root / "stage2",
                output_dirs=tuple(root / "stage2" for root in roots),
                input_suffix=mode.stage2_input_suffix,
                output_suffixes=mode.stage2_output_suffixes,
                association_required=mode.stage2_association_rule is not None,
                association_scope="per_science" if mode.stage2_association_rule else None,
            )
        )
    if mode.stage3_class in classes:
        stages.append(
            PipelineStage(
                name=mode.stage3_class,
                inputs=calints_inputs,
                output_dir=common_root / "stage3",
                output_dirs=tuple(root / "stage3" for root in roots),
                input_suffix=mode.stage3_input_suffix,
                output_suffixes=mode.stage3_output_suffixes,
                association_required=True,
            )
        )
    notes = tuple(dict.fromkeys(path.note for path in paths if path.note is not None))
    if mode.stage2_association_rule:
        notes += (
            (
                "Stage 2 resolves archived official nod associations, one science exposure per association. "
                "Execution requires every archived member; missing or ambiguous assignments fail before science downloads."
            ),
        )
    return ReductionPlan(
        group=group,
        archive_products=group.products,
        stages=tuple(stages),
        notes=notes,
    )


def _replace_suffix(filename: str, old: str, new: str) -> Path:
    expected = f"{old}.fits"
    if not filename.endswith(expected):
        raise PlanningError(f"Cannot derive {new} name from {filename}.")
    return Path(f"{filename[: -len(expected)]}{new}.fits")
