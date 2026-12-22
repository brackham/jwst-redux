"""Single-product download and official pipeline orchestration."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import WriteConfig
from .exceptions import JWSTReduxError, PipelineExecutionError
from .mast.download import DownloadResult, ProductDownloader, ensure_downloaded
from .mast.query import DiscoveryResult, discover
from .models import Exposure, SelectedExposure, SelectedProduct
from .modes import BOTS_MODE, mode_key, observing_mode_for
from .pipeline.runner import (
    PipelineCallable,
    existing_stage1_outputs,
    expected_stage1_outputs,
    expected_stage2_outputs,
    pipeline_log_summary,
    resolve_crds_context,
    run_detector1,
    run_spec2,
)
from .progress import Activity, Branch, Member, Reused, report
from .provenance import ManifestStore, make_run_key, software_versions, utc_now
from .retention import RetentionResult, apply_retention
from .selection import select_exposure, select_stage1_product
from .stage3_association import Stage3Association, create_tso3_association
from .workspace import Workspace, bind_exposure

Discoverer = Callable[[Any], DiscoveryResult]
ContextResolver = Callable[[str], str]


@dataclass(frozen=True)
class DownloadWorkflowResult:
    selected: SelectedProduct
    download: DownloadResult
    manifest_entry: dict[str, Any]


@dataclass(frozen=True)
class Stage1WorkflowResult:
    selected: SelectedProduct
    download: DownloadResult
    status: str
    outputs: tuple[Path, ...]
    elapsed_seconds: float
    crds_context: str
    log_path: Path
    manifest_entry: dict[str, Any]


@dataclass(frozen=True)
class Stage2WorkflowResult:
    selected: SelectedProduct
    status: str
    input_path: Path
    outputs: tuple[Path, ...]
    elapsed_seconds: float
    crds_context: str
    log_path: Path
    manifest_entry: dict[str, Any]


@dataclass(frozen=True)
class ThroughWorkflowResult:
    segments: tuple[SegmentWorkflowResult, ...]
    stage3_readiness: Stage3Readiness | None = None
    stage3: Stage3WorkflowResult | None = None
    retention: RetentionResult | None = None


@dataclass(frozen=True)
class SegmentWorkflowResult:
    """The completed or resumed pipeline work for one exposure segment."""

    stage1: Stage1WorkflowResult
    stage2: Stage2WorkflowResult | None = None


@dataclass(frozen=True)
class Stage3Readiness:
    """Intact Stage 2 products available for the planned official Stage 3 association."""

    selected: SelectedExposure
    calibrated_inputs: tuple[Path, ...]
    upstream_stage2_run_ids: tuple[str, ...]

    @property
    def calints_inputs(self) -> tuple[Path, ...]:
        """Backward-compatible name for existing TSO clients."""
        return self.calibrated_inputs


@dataclass(frozen=True)
class Stage3WorkflowResult:
    """One official Stage 3 invocation (or resume) for the selected scope."""

    readiness: Stage3Readiness
    association: Stage3Association
    status: str
    outputs: tuple[Path, ...]
    elapsed_seconds: float
    crds_context: str
    log_path: Path
    manifest_entry: dict[str, Any]


def download_selected(
    config: WriteConfig,
    *,
    overwrite: bool = False,
    discoverer: Discoverer | None = None,
    downloader: ProductDownloader | None = None,
) -> DownloadWorkflowResult:
    """Discover through the domain model and download exactly the configured product."""
    selected = _discover_selected(config, discoverer)
    config = bind_exposure(config, selected)
    workspace = _workspace(config)
    workspace.create()
    manifest = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    manifest.initialize()
    run_id = str(uuid.uuid4())
    started = utc_now()
    software = software_versions()
    entry = {
        **_base_entry(config, selected),
        "run_id": run_id,
        "operation": "download",
        "status": "running",
        "start_time": started,
        "end_time": None,
        "software": software,
        "requested_crds_context": config.crds_context,
    }
    manifest.append(entry)
    try:
        result = ensure_downloaded(
            selected.product,
            workspace.raw,
            overwrite=overwrite or config.overwrite,
            downloader=downloader,
        )
        manifest.update(
            run_id,
            {
                "status": "success",
                "end_time": utc_now(),
                "download": _download_record(result),
                "input_path": str(result.path),
            },
        )
    except Exception as error:
        manifest.update(
            run_id,
            {"status": "failed", "end_time": utc_now(), "error": repr(error)},
        )
        raise
    return DownloadWorkflowResult(selected, result, manifest.entries()[-1])


def run_selected_stage1(
    config: WriteConfig,
    *,
    overwrite: bool = False,
    discoverer: Discoverer | None = None,
    downloader: ProductDownloader | None = None,
    pipeline: PipelineCallable | None = None,
    context_resolver: ContextResolver | None = None,
    _selected: SelectedProduct | None = None,
) -> Stage1WorkflowResult:
    """Run Detector1 for a single-product selected exposure.

    Multi-segment callers should use :func:`run_selected_through`, which invokes this
    implementation once per validated segment.
    """
    selected = _selected or _discover_selected(config, discoverer)
    config = bind_exposure(config, selected)
    workspace = _workspace(config)
    workspace.create()
    manifest = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    manifest.initialize()

    run_id = str(uuid.uuid4())
    log_path = workspace.logs / f"stage1-{selected.product.filename[:-5]}-{run_id[:8]}.log"
    software = software_versions()
    manifest.append(
        {
            **_base_entry(config, selected),
            "run_id": run_id,
            "operation": "stage1",
            "status": "running",
            "start_time": utc_now(),
            "end_time": None,
            "log_path": str(log_path),
            "software": software,
            "requested_crds_context": config.crds_context,
        }
    )

    pipeline_started: float | None = None
    try:
        report(Activity("Checking raw input"))
        download = ensure_downloaded(
            selected.product,
            workspace.raw,
            overwrite=overwrite or config.overwrite,
            downloader=downloader,
        )
        if download.reused:
            report(Reused("raw input"))
        report(Activity("Checking Stage 1 inputs and CRDS"))
        _validate_nirspec_file_metadata(
            download.path,
            selected.exposure,
            selected.product.detector or selected.exposure.detector,
        )
        crds_context = (context_resolver or resolve_crds_context)(config.crds_context)
        outputs = expected_stage1_outputs(
            download.path, workspace.stage1, is_tso=observing_mode_for(selected.exposure).is_tso
        )
        input_record = manifest.file_record(download.path)
        run_key = make_run_key(
            {
                **_resume_identity(
                    config, selected, download.path, outputs, software, crds_context
                ),
                "input_file": input_record,
            }
        )
        manifest.update(
            run_id,
            {
                "run_key": run_key,
                "software": software,
                "crds_context": crds_context,
                "download": _download_record(download),
                "input_path": str(download.path),
                "input_file": input_record,
            },
        )

        previous = None if overwrite or config.overwrite else manifest.successful_run(run_key)
        if previous is None and not (overwrite or config.overwrite):
            previous = manifest.successful_entry(
                "stage1",
                {
                    # The representative selector is not a per-file dependency
                    # inside an isolated group workspace. Older manifests used
                    # that selector for every member; keep those successes reusable.
                    **{
                        key: value
                        for key, value in _base_entry(config, selected).items()
                        if key != "selection" or config.group_id is None
                    },
                    "crds_context": crds_context,
                    "input_path": str(download.path),
                    "input_file": input_record,
                },
                {
                    key: software[key]
                    for key in ("jwst_redux_version", "python_version", "jwst_version")
                },
            )
        if previous is None and config.resume_target_alias and not (overwrite or config.overwrite):
            previous = manifest.successful_entry(
                "stage1",
                {
                    **{
                        key: value
                        for key, value in _base_entry(config, selected).items()
                        if key != "selection"
                    },
                    "scientific_target": config.resume_target_alias,
                    "crds_context": crds_context,
                    "input_path": str(download.path),
                    "input_file": input_record,
                },
                {
                    key: software[key]
                    for key in ("jwst_redux_version", "python_version", "jwst_version")
                },
            )
        if previous is not None:
            resumed_outputs = existing_stage1_outputs(
                download.path, workspace.stage1, is_tso=observing_mode_for(selected.exposure).is_tso
            )
            output_records = [
                {
                    **_file_record(path, observing_mode_for(selected.exposure).stage2_input_suffix),
                    **manifest.file_record(path),
                }
                for path in resumed_outputs
            ]
            log_path.write_text(
                "jwst-redux: Detector1Pipeline skipped; matching successful manifest run "
                f"{previous['run_id']} remains complete.\n",
                encoding="utf-8",
            )
            manifest.update(
                run_id,
                {
                    "status": "skipped",
                    "end_time": utc_now(),
                    "elapsed_processing_seconds": 0.0,
                    "outputs": output_records,
                    "resumed_from_run_id": previous["run_id"],
                },
            )
            report(Reused("Stage 1"))
            return Stage1WorkflowResult(
                selected=selected,
                download=download,
                status="skipped",
                outputs=resumed_outputs,
                elapsed_seconds=0.0,
                crds_context=crds_context,
                log_path=log_path,
                manifest_entry=manifest.entries()[-1],
            )

        report(Activity("Stage 1", "Detector1Pipeline"))
        pipeline_started = time.monotonic()
        stage1 = run_detector1(
            download.path,
            workspace.stage1,
            log_path,
            crds_context,
            config.overrides_for("Detector1Pipeline"),
            pipeline=pipeline,
            is_tso=observing_mode_for(selected.exposure).is_tso,
        )
        output_records = [
            {
                **_file_record(path, observing_mode_for(selected.exposure).stage2_input_suffix),
                **manifest.file_record(path),
            }
            for path in stage1.outputs
        ]
        manifest.update(
            run_id,
            {
                "status": "success",
                "end_time": utc_now(),
                "elapsed_processing_seconds": stage1.elapsed_seconds,
                "outputs": output_records,
            },
        )
        return Stage1WorkflowResult(
            selected=selected,
            download=download,
            status="success",
            outputs=stage1.outputs,
            elapsed_seconds=stage1.elapsed_seconds,
            crds_context=crds_context,
            log_path=log_path,
            manifest_entry=manifest.entries()[-1],
        )
    except Exception as error:
        elapsed = 0.0 if pipeline_started is None else time.monotonic() - pipeline_started
        manifest.update(
            run_id,
            {
                "status": "failed",
                "end_time": utc_now(),
                "elapsed_processing_seconds": elapsed,
                "error": repr(error),
            },
        )
        if isinstance(error, JWSTReduxError):
            raise
        raise PipelineExecutionError(f"Detector1Pipeline failed: {error}") from error


def run_selected_through(
    config: WriteConfig,
    *,
    through: str = "stage1",
    overwrite: bool = False,
    discoverer: Discoverer | None = None,
    downloader: ProductDownloader | None = None,
    detector1_pipeline: PipelineCallable | None = None,
    spec2_pipeline: PipelineCallable | None = None,
    tso3_pipeline: PipelineCallable | None = None,
    spec3_pipeline: PipelineCallable | None = None,
    context_resolver: ContextResolver | None = None,
) -> ThroughWorkflowResult:
    """Run every validated segment of the selected exposure in segment order."""
    if through not in {"stage1", "stage2", "stage3"}:
        raise PipelineExecutionError(f"Unsupported --through stage: {through}")
    report(Activity("Preparing selection", config.selection.exposure_id))
    if observing_mode_for_query(config).execution_scope == "group":
        from .group_workflow import run_group_through

        result = (discoverer or discover)(config.discovery)
        return run_group_through(
            config,
            result,
            through=through,
            overwrite=overwrite,
            downloader=downloader,
            detector1_pipeline=detector1_pipeline,
            spec2_pipeline=spec2_pipeline,
            stage3_pipeline=spec3_pipeline,
            context_resolver=context_resolver,
        )
    selected_exposure = _discover_selected_exposure(config, discoverer)
    report(Branch((selected_exposure.exposure,), through, selected_exposure.exposure.detector))
    report(Activity("Resolving workspace"))
    config = bind_exposure(config, selected_exposure)
    from .pipeline.stages import pipeline_path_for

    tso3_supported = "Tso3Pipeline" in pipeline_path_for(selected_exposure.exposure).classes
    if through == "stage3" and not tso3_supported:
        raise PipelineExecutionError(
            "Selected exposure does not have a planned TSO3 endpoint: "
            f"{selected_exposure.exposure.exposure_id}."
        )
    if through != "stage1" and config.retention == "final" and not (overwrite or config.overwrite):
        from .exposure_resume import retained_exposure

        report(Activity("Checking retained endpoint", through))
        resumed = retained_exposure(
            config, selected_exposure, through, context_resolver or resolve_crds_context
        )
        if resumed is not None:
            report(Reused(f"Stage {through[-1]} endpoint"))
            if config.qa_enabled:
                _generate_qa_without_affecting_pipeline(config, (through,))
            return resumed
    segment_results: list[SegmentWorkflowResult] = []
    qa_succeeded = True
    for index, product in enumerate(selected_exposure.products, 1):
        selected = SelectedProduct(
            dataset=selected_exposure.dataset,
            exposure=selected_exposure.exposure,
            product=product,
        )
        report(Member(selected, index, len(selected_exposure.products)))
        stage1 = run_selected_stage1(
            config,
            overwrite=overwrite,
            discoverer=None,
            downloader=downloader,
            pipeline=detector1_pipeline,
            context_resolver=context_resolver,
            _selected=selected,
        )
        if config.qa_enabled:
            qa_succeeded = (
                _generate_qa_without_affecting_pipeline(config, ("stage1",)) and qa_succeeded
            )
        stage2 = (
            _run_selected_stage2(
                config,
                stage1,
                overwrite=overwrite,
                pipeline=spec2_pipeline,
            )
            if through in {"stage2", "stage3"}
            else None
        )
        if stage2 is not None and config.qa_enabled:
            qa_succeeded = (
                _generate_qa_without_affecting_pipeline(config, ("stage2",)) and qa_succeeded
            )
        segment_results.append(SegmentWorkflowResult(stage1=stage1, stage2=stage2))
    report(Member())
    if through in {"stage2", "stage3"} and tso3_supported:
        report(Activity("Checking Stage 3 inputs"))
    readiness = (
        stage3_readiness(config, selected_exposure=selected_exposure)
        if through in {"stage2", "stage3"} and tso3_supported
        else None
    )
    stage3 = (
        _run_selected_stage3(
            config,
            readiness,
            overwrite=overwrite,
            pipeline=tso3_pipeline,
            context_resolver=context_resolver,
        )
        if through == "stage3" and readiness is not None
        else None
    )
    if stage3 is not None and config.qa_enabled:
        qa_succeeded = _generate_qa_without_affecting_pipeline(config, ("stage3",)) and qa_succeeded
    stage_entries = {
        "stage1": tuple(segment.stage1.manifest_entry for segment in segment_results),
        "stage2": tuple(
            segment.stage2.manifest_entry
            for segment in segment_results
            if segment.stage2 is not None
        ),
        "stage3": () if stage3 is None else (stage3.manifest_entry,),
    }
    retention = apply_retention(
        config,
        through,
        stage_entries,
        qa_succeeded=qa_succeeded,
    )
    return ThroughWorkflowResult(
        segments=tuple(segment_results),
        stage3_readiness=readiness,
        stage3=stage3,
        retention=retention,
    )


def _generate_qa_without_affecting_pipeline(config: WriteConfig, stages: tuple[str, ...]) -> bool:
    """Generate derived QA without allowing plot failures to affect calibration."""
    report(Activity("Checking QA", f"Stage {stages[0][-1]}"))
    from .qa.workflow import generate_qa

    try:
        results = generate_qa(config, stages=stages)
    except Exception:  # noqa: BLE001 - QA must never invalidate calibration success.
        # QA failures are recorded by the QA layer; pipeline success remains valid.
        return False
    return bool(results) and all(result.status in {"success", "skipped"} for result in results)


def resolve_stage1_rateints(manifest_entry: dict[str, Any]) -> Path:
    """Resolve the intact Stage 1 integration product recorded by the manifest."""
    if manifest_entry.get("operation") != "stage1" or manifest_entry.get("status") != "success":
        raise PipelineExecutionError("Stage 2 requires a successful Stage 1 manifest entry.")
    records = manifest_entry.get("outputs")
    if not isinstance(records, list):
        raise PipelineExecutionError("Successful Stage 1 manifest entry has no output records.")
    candidates = [
        record
        for record in records
        if isinstance(record, dict)
        and (
            record.get("product_type") == "rateints"
            or str(record.get("path", "")).endswith("_rateints.fits")
        )
    ]
    if len(candidates) != 1:
        raise PipelineExecutionError(
            "Successful Stage 1 manifest entry must record exactly one _rateints product."
        )
    record = candidates[0]
    path = Path(str(record["path"]))
    size = record.get("size_bytes")
    if not path.is_file() or not isinstance(size, int) or size <= 0 or path.stat().st_size != size:
        raise PipelineExecutionError(f"Recorded Stage 1 input is missing or changed: {path}")
    return path


def stage3_readiness(
    config: WriteConfig,
    *,
    discoverer: Discoverer | None = None,
    selected_exposure: SelectedExposure | None = None,
) -> Stage3Readiness:
    """Resolve all intact Stage-2 `_calints` products for selected TSO3 execution."""
    selected = selected_exposure or _discover_selected_exposure(config, discoverer)
    config = bind_exposure(config, selected)
    workspace = _workspace(config)
    if not workspace.manifest.is_file():
        raise PipelineExecutionError(
            f"Stage 3 is not ready: no manifest exists for {selected.exposure.exposure_id}."
        )
    manifest = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    calints_inputs: list[Path] = []
    run_ids: list[str] = []
    for product in selected.products:
        entry = manifest.successful_entry(
            "stage2",
            {
                **_base_entry(
                    config,
                    SelectedProduct(selected.dataset, selected.exposure, product),
                    pipeline_class="jwst.pipeline.Spec2Pipeline",
                    parameter_overrides=config.overrides_for("Spec2Pipeline"),
                ),
            },
            {},
        )
        if entry is None:
            raise PipelineExecutionError(
                "Stage 3 is not ready: no intact successful Stage 2 run for "
                f"segment {product.segment_number:03d} of {selected.exposure.exposure_id}."
            )
        calints = _manifest_stage2_calints(entry)
        calints_inputs.append(calints)
        run_ids.append(str(entry["run_id"]))
    return Stage3Readiness(
        selected=selected,
        calibrated_inputs=tuple(calints_inputs),
        upstream_stage2_run_ids=tuple(run_ids),
    )


def _run_selected_stage3(
    config: WriteConfig,
    readiness: Stage3Readiness,
    *,
    overwrite: bool,
    pipeline: PipelineCallable | None,
    context_resolver: ContextResolver | None,
) -> Stage3WorkflowResult:
    """Create/reuse one association and run TSO3 for the selected exposure only."""
    report(Activity("Preparing Stage 3 association"))
    workspace = _workspace(config)
    manifest = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    selected = readiness.selected
    _validate_stage3_group(selected)
    for member in readiness.calints_inputs:
        _validate_nirspec_file_metadata(member, selected.exposure, selected.exposure.detector)
    association = create_tso3_association(
        readiness.calints_inputs,
        workspace.associations,
        _tso3_product_name(selected),
    )
    from .pipeline.workflow import execute_association

    crds_context = (context_resolver or resolve_crds_context)(config.crds_context)
    result = execute_association(
        manifest,
        {
            **_stage3_base_entry(config, selected),
            "requested_crds_context": config.crds_context,
            "association": _association_record(association, readiness),
        },
        association.path,
        workspace.stage3,
        workspace.logs,
        "Tso3Pipeline",
        "stage3",
        crds_context,
        config.overrides_for("Tso3Pipeline"),
        overwrite=overwrite or config.overwrite,
        pipeline=pipeline,
        classify=_stage3_file_record,
    )
    return Stage3WorkflowResult(
        readiness=readiness,
        association=association,
        status=result.status,
        outputs=result.outputs,
        elapsed_seconds=result.elapsed_seconds,
        crds_context=crds_context,
        log_path=result.log_path,
        manifest_entry=result.manifest_entry,
    )


def _manifest_stage2_calints(entry: dict[str, Any]) -> Path:
    records = entry.get("outputs")
    if not isinstance(records, list):
        raise PipelineExecutionError("Successful Stage 2 manifest entry has no output records.")
    candidates = [
        record
        for record in records
        if isinstance(record, dict)
        and (
            record.get("product_type") == "calints"
            or str(record.get("path", "")).endswith("_calints.fits")
        )
    ]
    if len(candidates) != 1:
        raise PipelineExecutionError(
            "Successful Stage 2 manifest entry must record exactly one _calints product."
        )
    record = candidates[0]
    path = Path(str(record["path"]))
    size = record.get("size_bytes")
    if not path.is_file() or not isinstance(size, int) or size <= 0 or path.stat().st_size != size:
        raise PipelineExecutionError(f"Recorded Stage 2 input is missing or changed: {path}")
    return path


def _run_selected_stage2(
    config: WriteConfig,
    stage1: Stage1WorkflowResult,
    *,
    overwrite: bool,
    pipeline: PipelineCallable | None,
) -> Stage2WorkflowResult:
    report(Activity("Checking Stage 2 inputs"))
    workspace = _workspace(config)
    manifest = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    resumed_from = stage1.manifest_entry.get("resumed_from_run_id")
    if isinstance(resumed_from, str):
        successful_stage1 = manifest.entry(resumed_from)
    else:
        stage1_run_key = stage1.manifest_entry.get("run_key")
        successful_stage1 = (
            manifest.successful_run(stage1_run_key) if isinstance(stage1_run_key, str) else None
        )
    if successful_stage1 is None:
        raise PipelineExecutionError("No intact successful Stage 1 manifest run is available.")
    input_path = resolve_stage1_rateints(successful_stage1)
    input_record = manifest.file_record(input_path)
    outputs = expected_stage2_outputs(input_path, workspace.stage2)
    software = software_versions()
    crds_context = stage1.crds_context
    run_key = make_run_key(
        {
            **_base_entry(
                config,
                stage1.selected,
                pipeline_class="jwst.pipeline.Spec2Pipeline",
                parameter_overrides=config.overrides_for("Spec2Pipeline"),
            ),
            "software": software,
            "crds_context": crds_context,
            "upstream_stage1_run_id": successful_stage1["run_id"],
            "input_path": str(input_path),
            "input_size_bytes": input_path.stat().st_size,
            "input_file": input_record,
            "output_paths": [str(path) for path in outputs],
        }
    )
    run_id = str(uuid.uuid4())
    log_path = workspace.logs / f"stage2-{input_path.name[:-5]}-{run_id[:8]}.log"
    manifest.append(
        {
            **_base_entry(
                config,
                stage1.selected,
                pipeline_class="jwst.pipeline.Spec2Pipeline",
                parameter_overrides=config.overrides_for("Spec2Pipeline"),
            ),
            "run_id": run_id,
            "run_key": run_key,
            "operation": "stage2",
            "status": "running",
            "start_time": utc_now(),
            "end_time": None,
            "log_path": str(log_path),
            "software": software,
            "requested_crds_context": config.crds_context,
            "crds_context": crds_context,
            "upstream_stage1_run_id": successful_stage1["run_id"],
            "input_path": str(input_path),
            "input_size_bytes": input_path.stat().st_size,
            "input_file": input_record,
            "input_product_type": "rateints",
        }
    )

    pipeline_started: float | None = None
    try:
        previous = None if overwrite or config.overwrite else manifest.successful_run(run_key)
        if previous is None and not (overwrite or config.overwrite):
            previous = manifest.successful_entry(
                "stage2",
                {
                    **_base_entry(
                        config,
                        stage1.selected,
                        pipeline_class="jwst.pipeline.Spec2Pipeline",
                        parameter_overrides=config.overrides_for("Spec2Pipeline"),
                    ),
                    "crds_context": crds_context,
                    "upstream_stage1_run_id": successful_stage1["run_id"],
                    "input_path": str(input_path),
                    "input_size_bytes": input_path.stat().st_size,
                    "input_file": input_record,
                },
                {
                    key: software[key]
                    for key in ("jwst_redux_version", "python_version", "jwst_version")
                },
            )
        if previous is not None and pipeline is None:
            from .pipeline.soss import validate_soss_stage2

            try:
                validate_soss_stage2(input_path, outputs, config.spec2_parameter_overrides)
            except PipelineExecutionError as error:
                log_path.write_text(
                    f"jwst-redux: cannot resume Spec2Pipeline: {error}\n", encoding="utf-8"
                )
                raise
        if previous is not None:
            output_records = manifest.refreshed_outputs(previous)
            log_path.write_text(
                "jwst-redux: Spec2Pipeline skipped; matching successful manifest run "
                f"{previous['run_id']} remains complete.\n",
                encoding="utf-8",
            )
            manifest.update(
                run_id,
                {
                    "status": "skipped",
                    "end_time": utc_now(),
                    "elapsed_processing_seconds": 0.0,
                    "outputs": output_records,
                    "resumed_from_run_id": previous["run_id"],
                    "pipeline_configuration": previous.get("pipeline_configuration"),
                    "pipeline_messages": {
                        "warning_count": 0,
                        "error_count": 0,
                        "warnings": [],
                        "errors": [],
                    },
                },
            )
            report(Reused("Stage 2"))
            return Stage2WorkflowResult(
                selected=stage1.selected,
                status="skipped",
                input_path=input_path,
                outputs=tuple(Path(record["path"]) for record in output_records),
                elapsed_seconds=0.0,
                crds_context=crds_context,
                log_path=log_path,
                manifest_entry=manifest.entries()[-1],
            )

        report(Activity("Stage 2", "Spec2Pipeline"))
        pipeline_started = time.monotonic()
        stage2 = run_spec2(
            input_path,
            workspace.stage2,
            log_path,
            crds_context,
            config.overrides_for("Spec2Pipeline"),
            pipeline=pipeline,
        )
        provenance = _pipeline_provenance(
            log_path,
            "Spec2Pipeline",
            workspace.stage2,
            config.overrides_for("Spec2Pipeline"),
        )
        output_records = [
            {**_stage2_file_record(path), **manifest.file_record(path)} for path in stage2.outputs
        ]
        manifest.update(
            run_id,
            {
                "status": "success",
                "end_time": utc_now(),
                "elapsed_processing_seconds": stage2.elapsed_seconds,
                "outputs": output_records,
                **provenance,
            },
        )
        return Stage2WorkflowResult(
            selected=stage1.selected,
            status="success",
            input_path=input_path,
            outputs=stage2.outputs,
            elapsed_seconds=stage2.elapsed_seconds,
            crds_context=crds_context,
            log_path=log_path,
            manifest_entry=manifest.entries()[-1],
        )
    except Exception as error:
        elapsed = 0.0 if pipeline_started is None else time.monotonic() - pipeline_started
        manifest.update(
            run_id,
            {
                "status": "failed",
                "end_time": utc_now(),
                "elapsed_processing_seconds": elapsed,
                "error": repr(error),
                **_pipeline_provenance(
                    log_path,
                    "Spec2Pipeline",
                    workspace.stage2,
                    config.overrides_for("Spec2Pipeline"),
                ),
            },
        )
        if isinstance(error, JWSTReduxError):
            raise
        raise PipelineExecutionError(f"Spec2Pipeline failed: {error}") from error


def _discover_selected(config: WriteConfig, discoverer: Discoverer | None) -> SelectedProduct:
    result = (discoverer or discover)(config.discovery)
    return select_stage1_product(result.datasets, config.selection)


def _discover_selected_exposure(
    config: WriteConfig, discoverer: Discoverer | None
) -> SelectedExposure:
    result = (discoverer or discover)(config.discovery)
    return select_exposure(result.datasets, config.selection)


def _base_entry(
    config: WriteConfig,
    selected: SelectedProduct,
    *,
    pipeline_class: str = "jwst.pipeline.Detector1Pipeline",
    parameter_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    exposure = selected.exposure
    product = selected.product
    entry = {
        "scientific_target": (
            (config.workspace_metadata or {}).get("scientific_target")
            if "scientific_target" in (config.workspace_metadata or {})
            else config.discovery.query.target or selected.exposure.target_name
        ),
        "selection": _selection_record(config),
        "scientific_dataset": dict(selected.dataset.identity),
        "exposure_identifier": exposure.exposure_id,
        "segment_number": product.segment_number,
        "archive_dataset_id": exposure.archive_id,
        "mast_product_uri": product.uri,
        "archive_filename": product.filename,
        "expected_raw_size_bytes": product.size_bytes,
        "pipeline_class": pipeline_class,
        "explicit_parameter_overrides": (
            config.overrides_for("Detector1Pipeline")
            if parameter_overrides is None
            else parameter_overrides
        ),
    }
    if exposure.instrument == "NIRSPEC":
        entry.update(
            {
                "instrument": exposure.instrument,
                "exposure_type": exposure.exposure_type,
                "detector": product.detector or exposure.detector,
                "grating": exposure.grating,
                "filter": exposure.filter,
                "subarray": exposure.subarray,
                "fixed_slit": exposure.fixed_slit,
            }
        )
    return entry


def _stage3_base_entry(config: WriteConfig, selected: SelectedExposure) -> dict[str, Any]:
    """Provenance shared by a single-exposure TSO3 association/run."""
    entry = {
        "scientific_target": (
            (config.workspace_metadata or {}).get("scientific_target")
            if "scientific_target" in (config.workspace_metadata or {})
            else config.discovery.query.target or selected.exposure.target_name
        ),
        "selection": _selection_record(config),
        "scientific_dataset": dict(selected.dataset.identity),
        "exposure_identifier": selected.exposure.exposure_id,
        "pipeline_class": "jwst.pipeline.Tso3Pipeline",
        "explicit_parameter_overrides": config.overrides_for("Tso3Pipeline"),
    }
    if mode_key(selected.exposure) == BOTS_MODE:
        entry.update(
            {
                "instrument": selected.exposure.instrument,
                "exposure_type": selected.exposure.exposure_type,
                "detector": selected.exposure.detector,
                "grating": selected.exposure.grating,
                "filter": selected.exposure.filter,
                "subarray": selected.exposure.subarray,
            }
        )
    return entry


def _validate_stage3_group(selected: SelectedExposure) -> None:
    """Confirm the selected parent exposure is eligible for one TSO3 group.

    Products cannot cross an incompatible boundary here: every member is
    selected from the same ``ScienceDataset -> Exposure`` parent chain.  The
    official metadata path is still checked so that an exposure unsupported by
    TSO3 (for example single-integration SOSS) cannot reach association creation.
    """
    from .pipeline.stages import pipeline_path_for

    pipeline_path = pipeline_path_for(selected.exposure)
    if "Tso3Pipeline" not in pipeline_path.classes:
        raise PipelineExecutionError(
            "Selected products are not compatible with an official TSO3 reduction group: "
            f"{selected.exposure.exposure_id} resolves to {pipeline_path.classes!r}."
        )
    detectors = {product.detector for product in selected.products}
    if mode_key(selected.exposure) == BOTS_MODE and detectors != {selected.exposure.detector}:
        raise PipelineExecutionError(
            "TSO3 association products do not match their detector-specific branch: "
            f"branch={selected.exposure.detector}, products={sorted(str(x) for x in detectors)}."
        )


def _validate_nirspec_file_metadata(path: Path, exposure: Exposure, detector: str | None) -> None:
    """Verify a local BOTS branch against authoritative FITS metadata."""
    if exposure.instrument != "NIRSPEC":
        return
    from astropy.io import fits

    try:
        header = fits.getheader(path, 0)
    except Exception as error:
        raise PipelineExecutionError(
            f"Cannot read NIRSpec/BOTS metadata from {path}: {error}"
        ) from error
    expected = {
        "INSTRUME": exposure.instrument,
        "EXP_TYPE": exposure.exposure_type,
        "DETECTOR": detector,
        "GRATING": exposure.grating,
        "FILTER": exposure.filter,
        "SUBARRAY": exposure.subarray,
    }
    expected.update(
        {
            key: getattr(exposure, field)
            for key, field in observing_mode_for(exposure).validate_fits_fields
        }
    )
    mismatches = []
    for keyword, value in expected.items():
        actual = header.get(keyword)
        normalized = None if actual is None else str(actual).strip().upper()
        if value is not None and normalized != value:
            mismatches.append(f"{keyword}={actual!r} (expected {value!r})")
    if mismatches:
        raise PipelineExecutionError(
            f"NIRSpec/BOTS branch metadata mismatch for {path}: " + ", ".join(mismatches)
        )


def _tso3_product_name(selected: SelectedExposure) -> str:
    exposure_id = selected.exposure.exposure_id
    if not exposure_id:
        raise PipelineExecutionError(
            "Cannot name a TSO3 association without an exposure identifier."
        )
    detector = selected.exposure.detector if mode_key(selected.exposure) == BOTS_MODE else None
    suffix = "" if detector is None else f"_{detector.lower()}"
    return f"{exposure_id}{suffix}_tso3"


def _association_record(
    association: Stage3Association, readiness: Stage3Readiness
) -> dict[str, Any]:
    return {
        **association.record(),
        "official_rule": "jwst.associations.asn_from_list.DMS_Level3_Base",
        "member_calints_paths": [str(path) for path in association.member_paths],
        "upstream_stage2_run_ids": list(readiness.upstream_stage2_run_ids),
    }


def _resume_identity(
    config: WriteConfig,
    selected: SelectedProduct,
    input_path: Path,
    outputs: tuple[Path, ...],
    software: dict[str, Any],
    crds_context: str,
) -> dict[str, Any]:
    return {
        **_base_entry(config, selected),
        "software": software,
        "crds_context": crds_context,
        "input_path": str(input_path),
        "output_paths": [str(path) for path in outputs],
    }


def _workspace(config: WriteConfig) -> Workspace:
    """Resolve the write workspace isolated by the complete selected exposure."""
    return Workspace.for_config(config)


def _selection_record(config: WriteConfig) -> dict[str, str]:
    """Stable, readable selector retained on every pipeline manifest entry."""
    selection = config.selection
    record = {
        "program_id": selection.program_id,
        "observation_id": selection.observation_id,
        "visit_number": selection.visit_number,
        "exposure_number": selection.resolved_exposure_number,
        "exposure_id": selection.exposure_id,
        "label": selection.label,
        "workspace_name": selection.workspace_name,
    }
    if selection.detector is not None:
        record["detector"] = selection.detector
    return record


def _download_record(result: DownloadResult) -> dict[str, Any]:
    return {
        "status": "reused" if result.reused else "downloaded",
        "path": str(result.path),
        "size_bytes": result.size_bytes,
    }


def _file_record(path: Path, stage2_suffix: str = "_rateints") -> dict[str, Any]:
    product_type = path.stem.rsplit("_", maxsplit=1)[-1]
    roles = {
        "rate": "stage1_exposure_average",
        "rateints": "stage2_input",
        "ramp": "stage1_calibrated_ramp_intermediate",
    }
    if stage2_suffix != "_rateints":
        roles["rateints"] = "stage1_integration_intermediate"
    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "product_type": product_type,
        "role": "stage2_input"
        if "_" + product_type == stage2_suffix
        else roles.get(product_type, "stage1_output"),
    }


def _stage2_file_record(path: Path) -> dict[str, Any]:
    product_type = path.stem.rsplit("_", maxsplit=1)[-1]
    if product_type == "calints":
        role = "future_tso3_association_input"
        future_tso3_input = True
    elif product_type == "x1dints":
        role = "stage2_per_exposure_extracted_spectrum"
        future_tso3_input = False
    else:
        role = "stage2_intermediate_or_auxiliary"
        future_tso3_input = False
    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "product_type": product_type,
        "role": role,
        "future_tso3_association_input": future_tso3_input,
    }


def _stage3_file_record(path: Path) -> dict[str, Any]:
    """Classify the actual output of a TSO3 run without assuming a fixed set."""
    if path.name.endswith("_x1dints.fits"):
        product_type = "x1dints"
        role = "tso3_combined_extracted_spectrum"
    elif path.name.endswith("_whtlt.ecsv"):
        product_type = "whtlt"
        role = "tso3_white_light_curve"
    elif path.name.endswith("_crfints.fits"):
        product_type = "crfints"
        role = "tso3_outlier_flagged_integrations"
    else:
        product_type = path.suffix.removeprefix(".") or "unknown"
        role = "tso3_output"
    return {
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "product_type": product_type,
        "role": role,
    }


def _pipeline_provenance(
    log_path: Path,
    pipeline_name: str,
    output_dir: Path,
    parameter_overrides: dict[str, Any],
) -> dict[str, Any]:
    summary = pipeline_log_summary(log_path, pipeline_name)
    configuration = summary["pipeline_configuration"]
    if pipeline_name == "Spec2Pipeline":
        from .pipeline.soss import spec2_parameters

        configuration["effective_parameter_overrides"] = spec2_parameters(parameter_overrides)
    configuration["invocation"] = {
        "output_dir": str(output_dir),
        "save_results": True,
        "explicit_parameter_overrides": parameter_overrides,
    }
    return summary


def observing_mode_for_query(config: WriteConfig):
    from .modes import SUPPORTED_MODES

    return SUPPORTED_MODES[
        (config.discovery.query.instrument, config.discovery.query.exposure_type)
    ]
