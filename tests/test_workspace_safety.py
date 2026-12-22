"""End-to-end migration and identity checks with isolated official-format fixtures."""

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from astropy.io import fits
from test_batch import FakeDetector1, FakeSpec2, FakeTso3, _config, _discovery
from test_nirspec import _batch_config, _Detector1, _Spec2, _Tso3
from test_nirspec import _discovery as bots
from test_workspace_migration import forbidden, legacy_case
from typer.testing import CliRunner

from jwst_redux import cli, migration
from jwst_redux.batch import prepare_batch, run_batch
from jwst_redux.datasets import build_science_datasets
from jwst_redux.exceptions import JWSTReduxError
from jwst_redux.mast.query import DiscoveryResult
from jwst_redux.workspace import Workspace
from jwst_redux.workspace_paths import atomic_json, identity_key


def _tso_case(tmp_path, mode, retention):
    if mode == "bots":
        config, result = _batch_config(tmp_path, "G395H"), bots("G395H")
        stages = _Detector1(), _Spec2(), _Tso3()
    else:
        config = _config(tmp_path)
        # Both a segmented time series and a single-integration Spec2 endpoint.
        result = DiscoveryResult(
            build_science_datasets((_discovery().exposures[0], _discovery().exposures[2]))
        )
        stages = FakeDetector1(), FakeSpec2(), FakeTso3()
    config = replace(config, retention=retention, qa_enabled=False)
    exposures = tuple(
        replace(e, products=tuple(replace(p, size_bytes=2880) for p in e.products))
        for e in result.exposures
    )
    result = DiscoveryResult(build_science_datasets(exposures))

    class Downloader:
        def download_product(self, uri, destination):
            e = next(e for e in exposures if e.exposure_id in uri)
            header = fits.Header(
                {
                    "INSTRUME": e.instrument,
                    "EXP_TYPE": e.exposure_type,
                    "SUBARRAY": e.subarray,
                    "TSOVISIT": True,
                    "NINTS": e.integration_count,
                    "TARGPROP": e.target_name,
                }
            )
            if mode == "bots":
                header.update(
                    DETECTOR="NRS2" if "_nrs2_" in uri else "NRS1",
                    FILTER=e.filter,
                    GRATING=e.grating,
                )
            else:
                header.update(FILTER="CLEAR", PUPIL="GR700XD")
            fits.PrimaryHDU(header=header).writeto(destination)
            return "COMPLETE", None, None

    options = {
        "discoverer": lambda _: result,
        "downloader": Downloader(),
        "context_resolver": lambda _: "jwst_test.pmap",
    }
    first = run_batch(
        config,
        **options,
        detector1_pipeline=stages[0],
        spec2_pipeline=stages[1],
        tso3_pipeline=stages[2],
    )
    assert not first.failures
    for branch in first.prepared.branches:
        current = Workspace.for_config(branch.config)
        legacy = config.discovery.output_root / branch.config.selection.workspace_name
        current.root.rename(legacy)
        (legacy / "workspace.json").unlink()
        path = legacy / "manifest.json"
        atomic_json(path, migration._rebase(json.loads(path.read_text()), current.root, legacy))
    return config, result, options


@pytest.mark.parametrize("mode", ["soss", "bots"])
@pytest.mark.parametrize("retention", ["all", "final"])
def test_completed_tso_migration_and_resume(tmp_path, mode, retention):
    config, result, options = _tso_case(tmp_path, mode, retention)
    root = config.discovery.output_root
    items = migration.preview(root)
    assert len(items) == 2 and all(not i.issues for i in items)
    assert {
        Workspace.for_config(b.config).root
        for b in prepare_batch(config, discoverer=options["discoverer"]).branches
    } == {i.source for i in items}
    for item in items:
        for path in item.source.rglob("*.fits"):
            os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 101))
    for flags in ([], ["--adopt"], ["--apply"], ["--apply"]):
        invocation = CliRunner().invoke(cli.app, ["migrate-workspaces", str(root), *flags])
        assert invocation.exit_code == 0, invocation.output
        records = json.loads(invocation.stdout)["workspaces"]
        assert all(r["identity"]["products"] and r["file_count"] > 1 for r in records)
    changed = DiscoveryResult(
        build_science_datasets(
            tuple(
                replace(e, target_name="New alias", metadata={"targprop": "Changed"})
                for e in result.exposures
            )
        )
    )
    options["discoverer"] = lambda _: changed
    for _ in range(2):
        resumed = run_batch(
            config,
            **options,
            detector1_pipeline=forbidden,
            spec2_pipeline=forbidden,
            tso3_pipeline=forbidden,
        )
        assert not resumed.failures
        assert {Workspace.for_config(b.config).root for b in resumed.prepared.branches} == {
            i.destination for i in items
        }
        for b in resumed.branches:
            if b.branch.endpoint == "stage3":
                assert b.workflow.stage3.status == "skipped"
            else:
                assert b.workflow.segments[0].stage2.status == "skipped"
            history = json.loads(Workspace.for_config(b.branch.config).manifest.read_text())[
                "target_alias_history"
            ]
            assert history[-1][b.branch.exposure.exposure_id]["targprop"] == "Changed"


@pytest.mark.parametrize(
    "damage", ["missing", "association", "stale", "mixed", "symlink", "digest", "case"]
)
def test_unresumable_workspace_fails_before_rename(tmp_path, damage):
    config, _, source = legacy_case(tmp_path, retention="final")
    root = config.discovery.output_root
    destination = migration.preview(root)[0].destination
    manifest = source / "manifest.json"
    data = json.loads(manifest.read_text())
    endpoint = next(e for e in data["runs"] if e["operation"] == "stage3")
    output = Path(endpoint["outputs"][0]["path"])
    if damage == "missing":
        output.unlink()
    elif damage == "association":
        path = Path(endpoint["association"]["path"])
        path.write_bytes(path.read_bytes() + b" ")
    elif damage == "stale":
        endpoint["outputs"][0]["path"] = str(tmp_path / "old" / output.name)
    elif damage == "mixed":
        next(e for e in data["runs"] if e["operation"] == "stage1")["exposure_identifier"] = (
            "jw01128006001_0310c_99999"
        )
    elif damage == "symlink":
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(tmp_path / "missing")
    elif damage == "case":
        destination.with_name(destination.name.upper()).mkdir(parents=True)
    elif damage == "digest":
        for e in data["runs"]:
            for record in e.get("outputs", []):
                if record["path"] == str(output):
                    record["sha256"] = "0" * 64
    atomic_json(manifest, data)
    before = manifest.read_bytes()
    with pytest.raises(JWSTReduxError):
        migration.migrate(root)
    assert manifest.read_bytes() == before and source.is_dir()
    assert not (root / migration.JOURNAL).exists()


def test_offline_inventory_and_lock_do_not_read_science(monkeypatch, tmp_path):
    config, _, source = legacy_case(tmp_path)
    root = config.discovery.output_root
    raw = next((source / "raw").glob("*.fits"))
    with monkeypatch.context() as patch:
        patch.setattr(migration, "_offline", lambda p: p == raw)
        patch.setattr(migration, "checksum", forbidden)
        patch.setattr(fits, "getheader", forbidden)
        item = migration.preview(root)[0]
        assert item.cloud_only == 1 and item.can_adopt
        with pytest.raises(JWSTReduxError, match="cloud-only"):
            migration.migrate(root)
        migration.migrate(root, adopt=True)
    with migration._exclusive(raw), pytest.raises(JWSTReduxError, match="Locked"):
        migration.migrate(root)
    assert source.exists() and not (root / migration.JOURNAL).exists()


def test_duplicate_adopted_and_legacy_claims_fail(tmp_path):
    config, discovery, source = legacy_case(tmp_path)
    root = config.discovery.output_root
    other = source.with_name("duplicate")
    shutil.copytree(source, other)
    manifest = other / "manifest.json"
    atomic_json(manifest, migration._rebase(json.loads(manifest.read_text()), source, other))
    with pytest.raises(JWSTReduxError, match="Multiple"):
        migration.migrate(root, adopt=True)
    assert not (source / "workspace.json").exists()
    atomic_json(source / "workspace.json", migration.preview(root)[0].metadata)
    with pytest.raises(JWSTReduxError, match="Multiple"):
        prepare_batch(config, discoverer=lambda _: discovery)


def test_recovery_rechecks_tree_and_journal_paths(tmp_path, monkeypatch):
    config, _, source = legacy_case(tmp_path)
    root = config.discovery.output_root

    def crash(*args):
        raise OSError("crash")

    with monkeypatch.context() as patch:
        patch.setattr(migration, "_rename_no_replace", crash)
        with pytest.raises(OSError, match="crash"):
            migration.migrate(root)
    assert "Pending" in migration.preview(root)[0].issues[0]
    extra = source / "new-file"
    extra.write_bytes(b"concurrent writer")
    with pytest.raises(JWSTReduxError, match="changed"):
        migration.migrate(root)
    extra.unlink()
    path = next((root / migration.JOURNAL).glob("*.json"))
    journal = json.loads(path.read_text())
    atomic_json(path, {**journal, "new": str(tmp_path / "elsewhere")})
    with pytest.raises(JWSTReduxError, match="journal"):
        migration.migrate(root)
    assert source.exists() and not (tmp_path / "elsewhere").exists()
    atomic_json(path, journal)
    migration.migrate(root)
    assert not source.exists()


def test_subset_and_changed_alias_cannot_fork_or_shrink_assignment(tmp_path):
    config, discovery, source = legacy_case(tmp_path)
    subset = DiscoveryResult(
        build_science_datasets(
            tuple(replace(e, metadata={"targprop": "new label"}) for e in discovery.exposures[:2])
        )
    )
    with pytest.raises(JWSTReduxError, match="membership"):
        prepare_batch(config, discoverer=lambda _: subset)
    migration.migrate(config.discovery.output_root, adopt=True)
    descriptor = json.loads((source / "workspace.json").read_text())
    assert descriptor["reduction_id"] == identity_key(descriptor["identity"])
    with pytest.raises(JWSTReduxError, match="incomplete"):
        prepare_batch(config, discoverer=lambda _: subset)


def test_qa_resumes_after_relocation_and_tracks_alias(tmp_path):
    from test_fixedslit import _run

    from jwst_redux.qa.local import prepare_local_fixedslit_qa
    from jwst_redux.qa.workflow import generate_qa

    config, discovery, _ = legacy_case(tmp_path, retention="final")
    before = prepare_local_fixedslit_qa(config).branches[0]
    assert generate_qa(before.config, stages=("stage3",))[0].status == "success"
    migration.migrate(config.discovery.output_root)
    changed = DiscoveryResult(
        build_science_datasets(
            tuple(
                replace(e, target_name="New archive alias", metadata={"targprop": "New label"})
                for e in discovery.exposures
            )
        )
    )
    result = _run(config, changed, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not result.failures
    query = replace(config.discovery.query, archive_target_names=("New archive alias",))
    after = prepare_local_fixedslit_qa(
        replace(config, discovery=replace(config.discovery, query=query))
    ).branches[0]
    assert after.config.workspace_path != before.config.workspace_path
    assert generate_qa(after.config, stages=("stage3",))[0].status == "skipped"


def test_adopted_path_must_match_its_native_branch(tmp_path):
    config, _, source = legacy_case(tmp_path)
    root = config.discovery.output_root
    migration.migrate(root, adopt=True)
    path = source / "workspace.json"
    metadata = json.loads(path.read_text())
    metadata["proposed_path"] = metadata["proposed_path"].replace("visit001", "visit002")
    atomic_json(path, metadata)
    with pytest.raises(JWSTReduxError, match="native identity"):
        migration.migrate(root)
    assert source.exists()


def test_recovery_after_manifest_commit_preserves_exact_original(tmp_path, monkeypatch):
    config, _, source = legacy_case(tmp_path)
    root = config.discovery.output_root
    manifest = source / "manifest.json"
    original = manifest.read_bytes().replace(b"\n", b"\r\n")
    manifest.write_bytes(original)

    def interrupt(path, data):
        if path.name == "workspace.json":
            raise OSError("interrupted before assignment")
        atomic_json(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(migration, "atomic_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            migration.migrate(root)
    destination = migration.migrate(root)[0].destination
    assert (destination / migration.BACKUP).read_bytes() == original
    assert (destination / "workspace.json").is_file()
    assert not source.exists()


def test_legacy_tso3_membership_requires_verified_upstream_runs(tmp_path):
    config, _, options = _tso_case(tmp_path, "soss", "all")
    root = config.discovery.output_root
    for path in root.glob("*/manifest.json"):
        data = json.loads(path.read_text())
        for entry in data["runs"]:
            if entry["operation"] == "stage3":
                for key in ("member_files", "members", "source"):
                    entry["association"].pop(key)
        atomic_json(path, data)
    migration.migrate(root)
    result = run_batch(
        config,
        **options,
        detector1_pipeline=forbidden,
        spec2_pipeline=forbidden,
        tso3_pipeline=forbidden,
    )
    assert not result.failures
    assert result.branches[0].workflow.stage3.status == "skipped"


@pytest.mark.parametrize("change", ["context", "raw", "overrides", "association"])
def test_pruned_tso_endpoint_rechecks_scientific_dependencies(tmp_path, change):
    from jwst_redux.exposure_resume import retained_exposure
    from jwst_redux.selection import select_exposure

    config, result, options = _tso_case(tmp_path, "soss", "final")
    migration.migrate(config.discovery.output_root)
    branch = prepare_batch(config, discoverer=options["discoverer"]).branches[0]
    selected = select_exposure(result.datasets, branch.config.selection)
    workspace = Workspace.for_config(branch.config)
    context = options["context_resolver"]
    write = branch.config
    if change == "context":

        def context(_):
            return "another.pmap"
    elif change == "raw":
        raw = next(workspace.raw.glob("*.fits"))
        raw.write_bytes(b"X" + raw.read_bytes()[1:])
    elif change == "association":
        path = next(workspace.associations.glob("*_asn.json"))
        path.write_bytes(path.read_bytes() + b" ")
    else:
        write = replace(write, parameter_overrides={"steps": {"jump": {"skip": True}}})
    assert retained_exposure(write, selected, "stage3", context) is None


def test_retained_legacy_resume_before_relocation(tmp_path):
    config, _, options = _tso_case(tmp_path, "soss", "final")
    root = config.discovery.output_root
    for relocate in (False, True):
        if relocate:
            assert all(not item.issues for item in migration.preview(root))
            migration.migrate(root)
        resumed = run_batch(
            config,
            **options,
            detector1_pipeline=forbidden,
            spec2_pipeline=forbidden,
            tso3_pipeline=forbidden,
        )
        assert not resumed.failures
        assert resumed.branches[1].workflow.segments[0].stage2.status == "skipped"


def test_corrupt_archived_assignment_blocks_relocation(tmp_path):
    config, _, source = legacy_case(tmp_path)
    archived = next((source / "stage2" / "associations" / "archive").glob("*.json"))
    archived.write_bytes(archived.read_bytes() + b" ")
    with pytest.raises(JWSTReduxError, match="Archived association"):
        migration.migrate(config.discovery.output_root)
    assert source.exists()


def test_local_qa_refuses_cloud_only_manifest(monkeypatch, tmp_path):
    from jwst_redux import workspace_paths
    from jwst_redux.qa.local import prepare_local_fixedslit_qa

    config, _, source = legacy_case(tmp_path)
    inode = (source / "manifest.json").stat().st_ino
    monkeypatch.setattr(workspace_paths, "offline", lambda details: details.st_ino == inode)
    with pytest.raises(JWSTReduxError, match="Cloud-only"):
        prepare_local_fixedslit_qa(config)
