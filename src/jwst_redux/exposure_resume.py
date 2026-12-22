"""Verify pruned TSO endpoints from the existing retention and stage records."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from .file_identity import checksum
from .models import SelectedExposure, SelectedProduct
from .provenance import ManifestStore, software_versions, utc_now
from .workspace import Workspace


def retained_exposure(config, selected: SelectedExposure, through: str, resolve_context):
    """Resume only an intact, matching endpoint with a complete deletion receipt."""
    from .mast.download import DownloadResult
    from .stage1 import (
        SegmentWorkflowResult,
        Stage1WorkflowResult,
        Stage2WorkflowResult,
        Stage3Readiness,
        Stage3WorkflowResult,
        ThroughWorkflowResult,
        _base_entry,
        _stage3_base_entry,
        _tso3_product_name,
    )
    from .stage3_association import Stage3Association

    workspace = Workspace.for_config(config)
    if not workspace.manifest.is_file():
        return None
    store = ManifestStore.for_workspace(workspace.manifest, config.discovery.query.label)
    runs = store.entries()
    receipt = next((e for e in reversed(runs) if e["operation"] == "retention"), {})
    if not (
        receipt.get("status") == "success"
        and receipt.get("retention_policy") == "final"
        and receipt.get("endpoint") == through
        and receipt.get("deleted_paths")
    ):
        return None

    context = resolve_context(config.crds_context)
    versions = software_versions()

    def matches(entry, required):
        return (
            entry.get("status") == "success"
            and entry.get("crds_context") == context
            and all(entry.get(k) == v for k, v in required.items())
            and all(
                entry.get("software", {}).get(k) == versions[k]
                for k in (
                    "jwst_redux_version",
                    "python_version",
                    "jwst_version",
                    "astroquery_version",
                )
            )
        )

    def latest(operation, filename=None):
        return next(
            (
                e
                for e in reversed(runs)
                if e["operation"] == operation
                and e["status"] == "success"
                and (filename is None or e.get("archive_filename") == filename)
            ),
            {},
        )

    pairs = []
    calibrated = []
    deleted = set()
    for product in selected.products:
        member = SelectedProduct(selected.dataset, selected.exposure, product)
        first = latest("stage1", product.filename)
        second = latest("stage2", product.filename)
        raw = workspace.raw / product.filename
        if not matches(first, _base_entry(config, member)) or not matches(
            second,
            _base_entry(
                config,
                member,
                pipeline_class="jwst.pipeline.Spec2Pipeline",
                parameter_overrides=config.overrides_for("Spec2Pipeline"),
            ),
        ):
            return None
        raw_record = first.get("input_file") or {
            "path": first["input_path"],
            "size_bytes": first["download"]["size_bytes"],
        }
        rates = [o for o in first["outputs"] if o["path"].endswith("_rateints.fits")]
        cals = [o for o in second["outputs"] if o["path"].endswith("_calints.fits")]
        if (
            raw_record["path"] != str(raw)
            or not store.file_is_intact(raw_record)
            or second.get("upstream_stage1_run_id") != first["run_id"]
            or len(rates) != 1
            or second["input_path"] != rates[0]["path"]
            or len(cals) != 1
        ):
            return None
        for e in (first, second) if through == "stage3" else (first,):
            deleted.update(o["path"] for o in e["outputs"] if o["path"].endswith(".fits"))
        calibrated.append(Path(cals[0]["path"]))
        pairs.append((member, first, second, raw))
    if deleted != set(receipt["deleted_paths"]) or any(Path(p).exists() for p in deleted):
        return None

    if through == "stage3":
        endpoint = latest("stage3")
        if not matches(endpoint, _stage3_base_entry(config, selected)):
            return None
        record = endpoint["association"]
        path = Path(record["path"])
        ids = [second["run_id"] for _, _, second, _ in pairs]
        if (
            record["upstream_stage2_run_ids"] != ids
            or record["member_calints_paths"] != list(map(str, calibrated))
            or record["product_name"] != _tso3_product_name(selected)
            or not path.is_file()
            or checksum(path) != record["content_sha256"]
        ):
            return None
        members = json.loads(path.read_text())["products"][0]["members"]
        if (
            any(m["exptype"] != "science" for m in members)
            or [(path.parent / m["expname"]).resolve() for m in members] != calibrated
        ):
            return None
        outputs = endpoint["outputs"]
    else:
        outputs = [o for _, _, second, _ in pairs for o in second["outputs"]]
    if (
        not outputs
        or sorted(o["path"] for o in outputs) != sorted(receipt["endpoint_output_paths"])
        or not all(store.file_is_intact(o) for o in outputs)
    ):
        return None

    workspace.create()

    def skipped(entry, retained):
        run_id = str(uuid.uuid4())
        log = workspace.logs / f"{entry['operation']}-resume-{run_id[:8]}.log"
        log.write_text(f"Reused final products after retention {receipt['run_id']}.\n")
        row = {
            **entry,
            "run_id": run_id,
            "status": "skipped",
            "log_path": str(log),
            "start_time": utc_now(),
            "end_time": utc_now(),
            "elapsed_processing_seconds": 0.0,
            "resumed_from_run_id": entry["run_id"],
            "retention_run_id": receipt["run_id"],
            "software": versions,
            "outputs": store.refreshed_outputs(entry) if retained else [],
        }
        store.append(row)
        return log, row

    if through == "stage3":
        log, row = skipped(endpoint, True)
        readiness = Stage3Readiness(selected, tuple(calibrated), tuple(ids))
        association = Stage3Association(
            path,
            record["content_sha256"],
            tuple(calibrated),
            record["product_name"],
            True,
            record["official_rule"],
        )
        result = Stage3WorkflowResult(
            readiness,
            association,
            "skipped",
            tuple(Path(o["path"]) for o in outputs),
            0.0,
            context,
            log,
            row,
        )
        return ThroughWorkflowResult((), readiness, result)

    segments = []
    for member, first, second, raw in pairs:
        download = DownloadResult(raw, raw.stat().st_size, True)
        stage1 = Stage1WorkflowResult(
            member, download, "skipped", (), 0.0, context, *skipped(first, False)
        )
        stage2 = Stage2WorkflowResult(
            member,
            "skipped",
            Path(second["input_path"]),
            tuple(Path(o["path"]) for o in second["outputs"]),
            0.0,
            context,
            *skipped(second, True),
        )
        segments.append(SegmentWorkflowResult(stage1, stage2))
    return ThroughWorkflowResult(tuple(segments))
