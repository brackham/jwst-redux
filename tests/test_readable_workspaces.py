"""Native hierarchy, stable assignments and collision boundaries."""

import json
from dataclasses import replace

import numpy as np
import pytest
from test_batch import _config, _discovery
from test_fixedslit import _discovery as fixedslit_case

from jwst_redux.batch import prepare_batch
from jwst_redux.datasets import build_science_datasets
from jwst_redux.exceptions import JWSTReduxError
from jwst_redux.mast.query import DiscoveryResult
from jwst_redux.planning.associations import build_compatible_groups
from jwst_redux.workspace import Workspace
from jwst_redux.workspace_paths import (
    identity_for,
    native_sequence,
    relative_path,
    target_label,
    target_text,
)


@pytest.mark.parametrize(
    "value", [None, "", "  ", "--", "null", "None", "nan", "0.0", 0.0, np.ma.masked, "???", "123"]
)
def test_invalid_target_values_are_not_labels(value):
    assert target_text(value) is None or not any(c.isalnum() for c in value)
    first = _discovery().exposures[0]
    assert (
        target_label(
            (replace(first, target_name=value, metadata={"targprop": value, "targname": value}),)
        )
        is None
    )


def test_proposer_name_precedes_archive_alias_and_is_safe():
    first = _discovery().exposures[0]
    exposure = replace(
        first,
        target_name="unhelpful archive alias",
        metadata={"targprop": "  TIC49871464 ", "targname": "alias"},
    )
    assert target_label((exposure,)) == "tic49871464"
    assert (
        target_label((replace(exposure, metadata={"targprop": "../Étoile / A:*?"}),)) == "etoile-a"
    )
    assert (
        target_label(
            (replace(exposure, metadata={"targprop": np.ma.masked, "targname": "TOI-3884"}),)
        )
        == "toi-3884"
    )


def test_conflicting_proposer_names_omit_observation_label():
    first = _discovery().exposures[0]
    assert (
        target_label(
            (replace(first, metadata={"targprop": "A"}), replace(first, metadata={"targprop": "B"}))
        )
        is None
    )


def test_soss_hierarchy_and_native_filename(tmp_path):
    prepared = prepare_batch(_config(tmp_path), discoverer=lambda _: _discovery())
    branch = prepared.branches[0]
    workspace = Workspace.for_config(branch.config)
    assert (
        workspace.root.relative_to(tmp_path).as_posix()
        == "go5799/obs001-toi-3884/visit001/niriss-soss/clear-gr700xd-substrip256/exp00001-seq04101"
    )
    assert (
        branch.reduction.stages[0].inputs[0]
        == workspace.raw / branch.reduction.archive_products[0].filename
    )
    assert not tmp_path.joinpath("go5799").exists()  # Plan is read-only.


def test_fixedslit_hierarchy_and_activity_scope(tmp_path):
    config, result = fixedslit_case(tmp_path)
    branch = prepare_batch(config, discoverer=lambda _: result).branches[0]
    path = Workspace.for_config(branch.config).root
    assert "/nirSpec" not in str(path)
    assert "nirspec-fixedslit/g235m-f170lp-s200a1-subs200a1/seq0310c" in path.as_posix()
    assert branch.config.group_id not in path.parts
    assert branch.reduction.stages[0].output_dirs == (path / "stage1",)


def test_missing_target_is_usable_without_fabricated_name(tmp_path):
    config, result = fixedslit_case(tmp_path)
    exposures = tuple(replace(e, target_name=None, metadata={}) for e in result.exposures)
    result = DiscoveryResult(build_science_datasets(exposures))
    branch = prepare_batch(config, discoverer=lambda _: result).branches[0]
    assert Workspace.for_config(branch.config).root.parts[-5] == "obs006"


def test_changed_alias_keeps_assigned_location_and_internal_identity(tmp_path):
    config, result = fixedslit_case(tmp_path)
    branch = prepare_batch(config, discoverer=lambda _: result).branches[0]
    original = Workspace.for_config(branch.config)
    original.create()
    changed = DiscoveryResult(
        build_science_datasets(
            tuple(
                replace(e, target_name="New alias", metadata={"targprop": "New proposer alias"})
                for e in result.exposures
            )
        )
    )
    next_branch = prepare_batch(config, discoverer=lambda _: changed).branches[0]
    assert Workspace.for_config(next_branch.config).root == original.root
    assert next_branch.config.group_id == branch.config.group_id


def test_new_activity_gets_separate_group_and_path(tmp_path):
    config, result = fixedslit_case(tmp_path)
    originals = result.exposures
    extra = tuple(
        replace(
            e,
            exposure_id=e.exposure_id.replace("0310c", "0310d"),
            products=tuple(
                replace(
                    p,
                    exposure_id=p.exposure_id.replace("0310c", "0310d"),
                    filename=p.filename.replace("0310c", "0310d"),
                    uri=p.uri.replace("0310c", "0310d"),
                )
                for p in e.products
            ),
        )
        for e in originals
    )
    combined = DiscoveryResult(build_science_datasets(originals + extra))
    prepared = prepare_batch(config, discoverer=lambda _: combined)
    assert len(prepared.branches) == 2
    assert len({b.config.group_id for b in prepared.branches}) == 2
    assert len({Workspace.for_config(b.config).root for b in prepared.branches}) == 2


def test_subarrays_and_visits_do_not_share_identity(tmp_path):
    _, result = fixedslit_case(tmp_path)
    group = build_compatible_groups(result.datasets[0])[0]
    first = group.exposures[0]
    alternative = replace(
        group,
        compatibility=tuple(
            (k, "SUBS200A2" if k == "subarray" else v) for k, v in group.compatibility
        ),
    )
    assert identity_for(group) != identity_for(alternative)
    with pytest.raises(JWSTReduxError):
        native_sequence("not-a-jwst-id")
    assert relative_path(group) != relative_path(
        replace(
            group,
            exposures=(
                replace(
                    first,
                    visit_number="002",
                    exposure_id=first.exposure_id.replace("006001", "006002"),
                ),
            ),
        )
    )


def test_directory_collision_fails_without_merge(tmp_path):
    _config_value, result = fixedslit_case(tmp_path)
    group = build_compatible_groups(result.datasets[0])[0]
    path = tmp_path / relative_path(group)
    path.mkdir(parents=True)
    (path / "precious").write_text("preserve")
    with pytest.raises(JWSTReduxError, match="collision"):
        Workspace.planned(tmp_path, group)
    assert (path / "precious").read_text() == "preserve"


def test_duplicate_claims_fail_closed(tmp_path):
    _config_value, result = fixedslit_case(tmp_path)
    group = build_compatible_groups(result.datasets[0])[0]
    workspace = Workspace.planned(tmp_path, group)
    workspace.create()
    other = tmp_path / "groups" / "duplicate"
    other.mkdir(parents=True)
    (other / "workspace.json").write_text(json.dumps(workspace.metadata))
    with pytest.raises(JWSTReduxError, match="Multiple workspaces"):
        Workspace.planned(tmp_path, group)


def test_bots_layout_keeps_detector_branches_separate(tmp_path):
    from test_nirspec import _batch_config, _discovery

    config = _batch_config(tmp_path, "G395H")
    prepared = prepare_batch(config, discoverer=lambda _: _discovery("G395H"))
    roots = [Workspace.for_config(branch.config).root for branch in prepared.branches]
    assert len(set(roots)) == 2
    assert {root.parent.name for root in roots} == {
        "g395h-f290lp-sub2048-nrs1",
        "g395h-f290lp-sub2048-nrs2",
    }
    assert all("nirspec-bots" in root.parts for root in roots)


def test_target_alias_change_resumes_completed_group(tmp_path):
    from test_fixedslit import Detector1, Spec2, Spec3, _run

    config, discovery = fixedslit_case(tmp_path)
    config = replace(config, qa_enabled=False, retention="final")
    first = _run(config, discovery, detector=Detector1(), spec2=Spec2(), spec3=Spec3())
    assert not first.failures
    changed = DiscoveryResult(
        build_science_datasets(
            tuple(
                replace(e, target_name="Updated alias", metadata={"targprop": "New proposer label"})
                for e in discovery.exposures
            )
        )
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Alias change invoked calibration")

    resumed = _run(config, changed, detector=forbidden, spec2=forbidden, spec3=forbidden)
    assert not resumed.failures
    assert resumed.branches[0].workflow.stage3.status == "skipped"
    assert (
        Workspace.for_config(first.branches[0].branch.config).root
        == Workspace.for_config(resumed.branches[0].branch.config).root
    )


def test_inconsistent_native_metadata_fails_before_workspace_creation(tmp_path):
    _, result = fixedslit_case(tmp_path)
    group = build_compatible_groups(result.datasets[0])[0]
    bad = replace(group, exposures=tuple(replace(e, observation_id="999") for e in group.exposures))
    with pytest.raises(JWSTReduxError, match="conflicts with native"):
        Workspace.planned(tmp_path, bad)
    assert not (tmp_path / "go1128").exists()


def test_program_named_root_avoids_duplicate_program_directory(tmp_path):
    _, discovery = fixedslit_case(tmp_path)
    group = build_compatible_groups(discovery.datasets[0])[0]
    root = tmp_path / "go1128"
    workspace = Workspace.planned(root, group)
    assert workspace.root.relative_to(root).parts[0].startswith("obs006-")
    workspace.create()
    assert Workspace.planned(root, group).root == workspace.root
