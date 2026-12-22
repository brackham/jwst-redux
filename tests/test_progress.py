"""Check workflow events against real decisions made with offline test doubles."""

from dataclasses import replace

import pytest
import test_batch as batch
import test_fixedslit as fixed
import test_nirspec as bots
import test_retention as retention
import test_stage3 as soss
from test_mast_query import FakeArchiveClient
from typer.testing import CliRunner

from jwst_redux import cli
from jwst_redux.batch import prepare_batch, run_batch
from jwst_redux.exceptions import PipelineExecutionError
from jwst_redux.mast.query import discover
from jwst_redux.progress import Activity, BatchProgress, Branch, Member, Reused, observe, report
from jwst_redux.stage1 import run_selected_through


def test_batch_discovery_and_planning_order(tmp_path, exposure_records, product_records):
    config = batch._config(tmp_path)
    events = []
    client = FakeArchiveClient(exposure_records, product_records)
    with observe(events.append):
        prepared = prepare_batch(config, discoverer=lambda cfg: discover(cfg, client))
    assert len(prepared.branches) == 2
    assert [event.name for event in events] == [
        "Preparing batch",
        "Querying MAST for exposures",
        "Filtering exposures",
        "Retrieving product metadata",
        "Normalizing products",
        "Organizing science datasets",
        "Discovery complete",
        "Constructing reduction plans",
        "Resolving compatible groups",
        "Resolving workspaces",
        "Resolving compatible groups",
        "Resolving workspaces",
        "Preparing reduction plan",
        "Checking workspaces and resume",
        "Checking workspaces and resume",
        "Preparing batch summary",
    ]
    assert events[1].detail == "TOI-3884"
    assert events[3].detail == "2 matching exposures"
    assert events[5].detail == "6 science products"
    assert events[11].detail == "Dataset 2/2, group 1/1"
    assert events[-1].detail == "2 branches"
    assert not list(tmp_path.iterdir())


def test_segment_partial_then_full_resume_and_overwrite(tmp_path, exposure_records):
    config, discovery = soss._case(tmp_path, exposure_records)
    spec2 = soss.FakeSpec2(fail_segment=2)
    args = soss._arguments(
        discovery, soss.FakeDownloader(), soss.FakeDetector1(), spec2, soss.FakeTso3()
    )
    with pytest.raises(PipelineExecutionError, match="segment 2"):
        run_selected_through(config, **args)

    spec2.fail_segment = None
    events = []
    with observe(events.append):
        result = run_selected_through(config, **args)
    assert result.stage3.status == "success"
    assert [(e.index, e.total) for e in events if isinstance(e, Member) and e.selected] == [
        (1, 3),
        (2, 3),
        (3, 3),
    ]
    assert [e.operation for e in events if isinstance(e, Reused)] == [
        "raw input",
        "Stage 1",
        "Stage 2",
        "raw input",
        "Stage 1",
    ]
    assert events.count(Activity("Stage 1", "Detector1Pipeline")) == 1
    assert events.count(Activity("Stage 2", "Spec2Pipeline")) == 2
    assert events.index(Member()) < events.index(Activity("Preparing Stage 3 association"))
    assert events[-2:] == [Activity("Stage 3", "Tso3Pipeline"), Activity("Retention", "all")]

    events.clear()
    with observe(events.append):
        resumed = run_selected_through(config, **args)
    assert resumed.stage3.status == "skipped"
    assert events.count(Reused("raw input")) == events.count(Reused("Stage 2")) == 3
    assert Reused("Stage 3") in events
    assert not any(isinstance(e, Activity) and e.name.startswith("Stage ") for e in events)

    events.clear()
    with observe(events.append):
        run_selected_through(config, **args, overwrite=True)
    assert not any(isinstance(e, Reused) for e in events)
    assert events.count(Activity("Downloading raw input", "MAST")) == 3


@pytest.mark.parametrize("endpoint", ["stage2", "stage3"])
def test_retained_tso_endpoint_is_not_a_replayed_download(tmp_path, exposure_records, endpoint):
    config, discovery = retention._case(tmp_path, exposure_records, retention="final")
    retention._run(config, discovery, through=endpoint)
    events = []
    with observe(events.append):
        result = retention._run(config, discovery, through=endpoint)
    assert result.retention is None
    assert events[-1] == Reused(f"Stage {endpoint[-1]} endpoint")
    assert not any(isinstance(e, Member) for e in events)
    assert not any(isinstance(e, Activity) and "Downloading" in e.name for e in events)


@pytest.mark.parametrize("policy", ["continue", "stop"])
def test_batch_accounting_and_mixed_endpoints(tmp_path, monkeypatch, policy):
    config = batch._config(tmp_path, failure_policy=policy)
    prepared = prepare_batch(config, discoverer=lambda _: batch._discovery())
    prepared = replace(prepared, branches=prepared.branches[2:5])
    assert [b.endpoint for b in prepared.branches] == ["stage2", "stage3", "stage1"]
    spec2 = batch.FakeSpec2(fail_exposure=prepared.branches[1].exposure.exposure_id)
    args = (
        config,
        prepared,
        batch.FakeDownloader(),
        batch.FakeDetector1(),
        spec2,
        batch.FakeTso3(),
    )
    events = []
    with observe(events.append):
        result = batch._run(*args)
    counts = [e for e in events if isinstance(e, BatchProgress)]
    assert counts[:2] == [BatchProgress(3), BatchProgress(3, 1)]
    assert len(result.failures) == 1
    if policy == "stop":
        assert counts[2:] == [BatchProgress(3, 2, failed=1, unattempted=1)]
    else:
        assert counts[2:] == [BatchProgress(3, 2, failed=1), BatchProgress(3, 3, failed=1)]
    monkeypatch.setattr(cli, "load_batch_config", lambda _: config)
    monkeypatch.setattr(cli, "prepare_batch", lambda _: prepared)
    monkeypatch.setattr(cli, "run_batch", lambda *a, **kw: result)
    output = CliRunner().invoke(cli.app, ["run", "mock.yaml", "--all"])
    assert output.exit_code == 1 and "synthetic Spec2 failure" in output.stdout
    assert f"{counts[-1].unattempted} unattempted" in " ".join(output.stdout.split())
    assert "\x1b" not in output.output

    events.clear()
    spec2.fail_exposure = None
    with observe(events.append):
        resumed = batch._run(*args)
    assert not resumed.failures
    assert events[-1] == BatchProgress(3, 3, reused=1 if policy == "stop" else 2)
    assert not resumed.branches[1].calibration_reused  # Only its Stage 1 was reused.


def test_fixed_slit_group_identity_qa_and_endpoint_reuse(tmp_path, monkeypatch):
    config, discovery = fixed._discovery(tmp_path)
    config = replace(config, retention="final")
    events = []
    with observe(events.append):
        first = fixed._run(config, discovery)
    assert not first.failures
    assert Activity("Preparing Stage 2 associations") in events
    assert Activity("Stage 3", "Spec3Pipeline") in events
    assert events.index(Activity("Generating QA", "Stage 3")) < events.index(
        Activity("Retention", "final")
    )
    inputs = [e for e in events if isinstance(e, Member) and e.selected]
    assert [e.index for e in inputs] == [1, 2, 3, 1, 2, 3]
    assert len({e.selected.exposure.exposure_id for e in inputs}) == 3
    assert all(e.total == 3 and e.selected.product.detector == "NRS1" for e in inputs)
    branch = first.branches[0]
    monkeypatch.setattr(cli, "load_write_config", lambda _: branch.branch.config)
    monkeypatch.setattr(cli, "run_selected_through", lambda *a, **kw: branch.workflow)
    output = CliRunner().invoke(cli.app, ["run", "mock.yaml", "--through", "stage3"])
    assert output.exit_code == 0, output.output
    assert "Input jw" in output.stdout and "Spec3Pipeline complete" in output.stdout
    assert "TSO3" not in output.stdout

    events.clear()
    with observe(events.append):
        second = fixed._run(config, discovery)
    assert not second.failures
    assert Reused("Stage 3 endpoint") in events and Reused("QA") in events
    assert not any(isinstance(e, Member) for e in events)
    assert events[-1] == BatchProgress(1, 1, reused=1)


def test_bots_detector_and_segment_scope(tmp_path):
    config = bots._batch_config(tmp_path, "G395H")
    events = []
    with observe(events.append):
        result = run_batch(
            config,
            discoverer=lambda _: bots._discovery("G395H"),
            downloader=bots._Downloader(),
            detector1_pipeline=bots._Detector1(),
            spec2_pipeline=bots._Spec2(),
            tso3_pipeline=bots._Tso3(),
            context_resolver=lambda _: "jwst_test.pmap",
        )
    assert not result.failures
    assert {e.detector for e in events if isinstance(e, Branch)} == {"NRS1", "NRS2"}
    assert [
        (e.selected.product.detector, e.index)
        for e in events
        if isinstance(e, Member) and e.selected
    ] == [("NRS1", 1), ("NRS1", 2), ("NRS2", 1), ("NRS2", 2)]
    assert events[-1] == BatchProgress(2, 2)


def test_observer_failure_is_local_and_does_not_affect_discovery(
    tmp_path, exposure_records, product_records
):
    def broken(event):
        raise RuntimeError("broken UI")

    events = []
    with observe(events.append):
        with observe(broken):
            result = discover(
                batch._config(tmp_path).discovery,
                FakeArchiveClient(exposure_records, product_records),
            )
        report(Activity("After"))
    report(Activity("Outside"))
    assert len(result.datasets) == 2
    assert events == [Activity("After")]
