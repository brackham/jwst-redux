"""Relocation/adoption never invokes calibration and preserves recorded contents."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from test_fixedslit import Detector1, Spec2, Spec3, _discovery, _run
from typer.testing import CliRunner

from jwst_redux import cli, migration
from jwst_redux.batch import prepare_batch
from jwst_redux.exceptions import JWSTReduxError
from jwst_redux.file_identity import checksum
from jwst_redux.provenance import ManifestStore
from jwst_redux.workspace import Workspace
from jwst_redux.workspace_paths import atomic_json


def forbidden(*args, **kwargs):
    pytest.fail("Migration/resume invoked science calibration")


def legacy_case(tmp_path, *, retention="all", partial=False):
    config, discovery = _discovery(tmp_path)
    config = replace(config, retention=retention, qa_enabled=False)
    result = _run(
        config,
        discovery,
        detector=Detector1(),
        spec2=Spec2(fail_nod=2 if partial else None),
        spec3=Spec3(),
    )
    assert bool(result.failures) == partial
    branch = result.branches[0].branch
    workspace = Workspace.for_config(branch.config)
    old = workspace.root
    legacy = (
        config.discovery.output_root
        / "groups"
        / "nirspec-nrs_fixedslit-01128-006-001-90f340f7d2bc8301"
    )
    legacy.parent.mkdir(parents=True)
    old.rename(legacy)
    (legacy / "workspace.json").unlink()
    data = migration._rebase(json.loads((legacy / "manifest.json").read_text()), old, legacy)

    # Use the historical hash ID consistently throughout provenance.
    def legacy_id(value):
        if isinstance(value, dict):
            return {k: legacy.name if k == "group_id" else legacy_id(v) for k, v in value.items()}
        if isinstance(value, list):
            return [legacy_id(v) for v in value]
        return value

    data = legacy_id(data)
    from jwst_redux.group_resume import checkpoint_key

    for entry in data["runs"]:
        if "checkpoint_key" in entry:
            entry["checkpoint_key"] = checkpoint_key(
                replace(branch.config, group_id=legacy.name), branch.reduction.group
            )
    atomic_json(legacy / "manifest.json", data)
    return config, discovery, legacy


def stable_files(root):
    return {
        str(p.relative_to(root)): checksum(p)
        for p in root.rglob("*")
        if p.is_file()
        and p.name not in {"manifest.json", "workspace.json", ".manifest-before-relocation.json"}
    }


def test_preview_is_read_only_and_reports_destination(tmp_path):
    config, _discovery_result, old = legacy_case(tmp_path)
    before = {p: (p.stat().st_mtime_ns, checksum(p)) for p in old.rglob("*") if p.is_file()}
    items = migration.preview(config.discovery.output_root)
    assert len(items) == 1 and not items[0].issues
    assert "nirspec-fixedslit" in items[0].destination.parts
    assert not items[0].destination.exists()
    assert {p: (p.stat().st_mtime_ns, checksum(p)) for p in before} == before
    assert not (config.discovery.output_root / migration.JOURNAL).exists()
    cli_result = CliRunner().invoke(
        cli.app, ["migrate-workspaces", str(config.discovery.output_root)]
    )
    assert cli_result.exit_code == 0 and '"action": "dry-run"' in cli_result.output


@pytest.mark.parametrize("retention", ["all", "final"])
def test_move_preserves_bytes_checksums_and_completed_resume(tmp_path, retention):
    config, discovery, old = legacy_case(tmp_path, retention=retention)
    before = stable_files(old)
    original_manifest = (old / "manifest.json").read_bytes()
    item = migration.migrate(config.discovery.output_root)[0]
    assert not old.exists()
    assert stable_files(item.destination) == before
    assert (item.destination / ".manifest-before-relocation.json").read_bytes() == original_manifest
    assert not migration.preview(config.discovery.output_root)[0].issues
    migration.migrate(config.discovery.output_root)  # Rerunnable, no second move.
    result = _run(config, discovery, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures
    assert result.branches[0].workflow.stage3.status == "skipped"


def test_partially_completed_move_resumes_only_missing_calibration(tmp_path):
    config, discovery, _old = legacy_case(tmp_path, partial=True)
    migration.migrate(config.discovery.output_root)
    spec2, spec3 = Spec2(), Spec3()
    result = _run(config, discovery, detector=forbidden, spec2=spec2, spec3=spec3)
    assert not result.failures
    assert len(spec2.calls) == 2 and len(spec3.calls) == 1
    assert result.branches[0].workflow.segments[0].stage2.status == "skipped"


def test_adoption_keeps_location_and_historical_manifest(tmp_path):
    config, discovery, old = legacy_case(tmp_path)
    before = (old / "manifest.json").read_bytes()
    migration.migrate(config.discovery.output_root, adopt=True)
    assert old.is_dir()
    assert (old / "manifest.json").read_bytes() == before
    migration.migrate(config.discovery.output_root, adopt=True)
    branch = prepare_batch(config, discoverer=lambda _: discovery).branches[0]
    assert Workspace.for_config(branch.config).root == old
    result = _run(config, discovery, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures


@pytest.mark.parametrize("crash_after_rename", [False, True])
def test_interrupted_move_recovers_with_same_command(monkeypatch, tmp_path, crash_after_rename):
    config, discovery, old = legacy_case(tmp_path)
    before = stable_files(old)
    rename = migration._rename_no_replace

    def interrupted(source, destination):
        if crash_after_rename:
            rename(source, destination)
        raise OSError("simulated interruption")

    monkeypatch.setattr(migration, "_rename_no_replace", interrupted)
    with pytest.raises(OSError, match="interruption"):
        migration.migrate(config.discovery.output_root)
    journal = next((config.discovery.output_root / migration.JOURNAL).glob("*.json"))
    data = json.loads(journal.read_text())
    assert data["status"] == "prepared"
    active = Path(data["new"] if crash_after_rename else data["old"])
    with pytest.raises(JWSTReduxError, match="pending"):
        Workspace(active).create()
    monkeypatch.setattr(migration, "_rename_no_replace", rename)
    migration.migrate(config.discovery.output_root)
    assert json.loads(journal.read_text())["status"] == "complete"
    assert stable_files(Path(data["new"])) == before
    result = _run(config, discovery, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures


def test_destination_collision_never_overwrites_or_merges(tmp_path):
    config, _discovery_result, old = legacy_case(tmp_path)
    proposed = migration.preview(config.discovery.output_root)[0].destination
    proposed.mkdir(parents=True)
    (proposed / "precious").write_bytes(b"precious")
    assert migration.preview(config.discovery.output_root)[0].issues
    with pytest.raises(JWSTReduxError, match="blocked"):
        migration.migrate(config.discovery.output_root)
    assert old.is_dir() and (proposed / "precious").read_bytes() == b"precious"


def test_exclusive_rename_rejects_racing_empty_directory(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    with pytest.raises(OSError):
        migration._rename_no_replace(source, destination)
    assert source.is_dir() and destination.is_dir()


def test_cloud_timestamp_changes_verify_by_existing_digest(tmp_path):
    config, discovery, old = legacy_case(tmp_path)
    for path in old.rglob("*.fits"):
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 123456789))
    migration.migrate(config.discovery.output_root)
    result = _run(config, discovery, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures


def test_symlink_is_blocked_for_move_and_can_adopt(tmp_path):
    config, _discovery_result, old = legacy_case(tmp_path)
    (old / "linked").symlink_to(tmp_path)
    with pytest.raises(JWSTReduxError, match="Symlink"):
        migration.migrate(config.discovery.output_root)
    migration.migrate(config.discovery.output_root, adopt=True)
    assert (old / "workspace.json").is_file()


def test_invalid_native_provenance_cannot_migrate(tmp_path):
    config, _discovery_result, old = legacy_case(tmp_path)
    data = json.loads((old / "manifest.json").read_text())
    for entry in data["runs"]:
        if entry.get("operation") == "group":
            entry["compatibility"]["observation_id"] = "999"
    atomic_json(old / "manifest.json", data)
    assert migration.preview(config.discovery.output_root)[0].issues
    with pytest.raises(JWSTReduxError):
        migration.migrate(config.discovery.output_root, adopt=True)


def test_changed_recorded_output_blocks_migration(tmp_path):
    config, _discovery_result, old = legacy_case(tmp_path)
    store = ManifestStore(old / "manifest.json", config.discovery.query.label)
    output = next(e for e in reversed(store.entries()) if e.get("operation") == "stage3")[
        "outputs"
    ][0]
    path = Path(output["path"])
    path.write_bytes(b"bad!" + path.read_bytes()[4:])
    with pytest.raises(JWSTReduxError, match="identity does not verify"):
        migration.migrate(config.discovery.output_root)
    assert old.is_dir()


@pytest.mark.parametrize("mode", ["soss", "bots"])
def test_legacy_exposure_metadata_produces_matching_readable_assignment(tmp_path, mode):
    from astropy.io import fits
    from test_batch import _config as soss_config
    from test_batch import _discovery as soss_discovery
    from test_nirspec import _batch_config as bots_config
    from test_nirspec import _discovery as bots_discovery

    config = soss_config(tmp_path) if mode == "soss" else bots_config(tmp_path, "G395H")
    discovery = soss_discovery() if mode == "soss" else bots_discovery("G395H")
    branch = prepare_batch(config, discoverer=lambda _: discovery).branches[0]
    exposure = branch.exposure
    root = config.discovery.output_root / branch.config.selection.workspace_name
    (root / "raw").mkdir(parents=True)
    store = ManifestStore(root / "manifest.json", config.discovery.query.label)
    store.initialize()
    for product in branch.reduction.archive_products:
        if product.exposure_id != exposure.exposure_id:
            continue
        header = fits.Header(
            {
                "INSTRUME": exposure.instrument,
                "EXP_TYPE": exposure.exposure_type,
                "SUBARRAY": exposure.subarray,
                "TSOVISIT": True,
                "NINTS": exposure.integration_count,
                "TARGPROP": exposure.target_name,
            }
        )
        if mode == "soss":
            header["FILTER"], header["PUPIL"] = "CLEAR", "GR700XD"
        else:
            header["GRATING"], header["FILTER"] = exposure.grating, exposure.filter
        fits.PrimaryHDU(header=header).writeto(root / "raw" / product.filename)
        store.append(
            {
                "operation": "stage1",
                "status": "running",
                "scientific_target": config.discovery.query.target,
                "scientific_dataset": dict(branch.dataset.identity),
                "exposure_identifier": exposure.exposure_id,
                "selection": {"detector": branch.config.selection.detector},
                "archive_filename": product.filename,
                "mast_product_uri": product.uri,
            }
        )
    migration.migrate(config.discovery.output_root, adopt=True)
    repeated = prepare_batch(config, discoverer=lambda _: discovery).branches[0]
    assert Workspace.for_config(repeated.config).root == root
    item = migration.migrate(config.discovery.output_root)[0]
    assert item.destination == Workspace.for_config(branch.config).root


def test_failed_exclusive_rename_can_switch_to_in_place_adoption(monkeypatch, tmp_path):
    config, discovery, old = legacy_case(tmp_path)

    rename = migration._rename_no_replace

    def unsupported(*args):
        raise OSError("unsupported exclusive rename")

    monkeypatch.setattr(migration, "_rename_no_replace", unsupported)
    with pytest.raises(OSError):
        migration.migrate(config.discovery.output_root)
    migration.migrate(config.discovery.output_root, adopt=True)
    journal = next((config.discovery.output_root / migration.JOURNAL).glob("*.json"))
    assert json.loads(journal.read_text())["status"] == "cancelled"
    assert old.is_dir() and (old / "workspace.json").is_file()
    result = _run(config, discovery, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures
    monkeypatch.setattr(migration, "_rename_no_replace", rename)
    moved = migration.migrate(config.discovery.output_root)[0]
    assert moved.destination.is_dir() and not old.exists()
    assert len(list((config.discovery.output_root / migration.JOURNAL).glob("*.json"))) == 2
