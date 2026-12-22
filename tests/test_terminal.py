"""Exercise the CLI display without a real TTY, network, or calibration."""

import io
import logging
import sys
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_stage1 as single
import typer
from rich.console import Console
from test_mast_query import FakeArchiveClient
from typer.testing import CliRunner

from jwst_redux import cli, terminal
from jwst_redux.mast import query
from jwst_redux.models import SelectedProduct
from jwst_redux.progress import Activity, BatchProgress, Branch, Member, Reused, report
from jwst_redux.stage1 import run_selected_through
from jwst_redux.terminal import Display, terminal_progress


class Terminal(io.StringIO):
    """Signal when a background refresh reaches the screen."""

    def __init__(self):
        super().__init__()
        self.refreshed = threading.Event()

    def isatty(self):
        return True

    def write(self, text):
        length = super().write(text)
        if threading.current_thread() is not threading.main_thread():
            self.refreshed.set()
        return length


def _tty(monkeypatch):
    for key in ("CI", "BUILD_NUMBER", "GITHUB_ACTIONS", "TTY_INTERACTIVE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("COLUMNS", "90")
    out, err = Terminal(), Terminal()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    return out, err


def test_blocked_search_reports_before_client_and_updates_during_request(
    tmp_path, monkeypatch, exposure_records, product_records
):
    out, err = _tty(monkeypatch)
    config, _ = single._case(tmp_path, exposure_records)
    monkeypatch.setattr(cli, "load_discovery_config", lambda _: config.discovery)
    now = [0.0]
    monkeypatch.setattr(terminal, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class Archive(FakeArchiveClient):
        def __init__(self):
            assert "Querying MAST for exposures" in err.getvalue()
            super().__init__(exposure_records, product_records)

        def query_exposures(self, criteria, select_columns):
            now[0] = 73
            err.refreshed.clear()
            assert err.refreshed.wait(5)
            assert "00:01:13" in err.getvalue()
            return super().query_exposures(criteria, select_columns)

    monkeypatch.setattr(query, "MastClient", Archive)
    cli.search(tmp_path / "search.yaml")
    text = err.getvalue()
    assert "Retrieving product metadata" in text and "Preparing search summary" in text
    assert "ETA" not in text and "%" not in text
    assert "2 SOSS datasets" in out.getvalue()
    assert "Querying" not in out.getvalue()
    assert text.endswith("\x1b[?25h")


@pytest.mark.parametrize("out_tty,err_tty", [(True, False), (False, True), (False, False)])
def test_redirected_streams_have_no_animation(monkeypatch, out_tty, err_tty):
    out, err = _tty(monkeypatch)
    monkeypatch.setattr(out, "isatty", lambda: out_tty)
    monkeypatch.setattr(err, "isatty", lambda: err_tty)
    with terminal_progress(False):
        report(Activity("Hidden"))
        print("ordinary stdout")
        print("ordinary stderr", file=sys.stderr)
    assert out.getvalue() == "ordinary stdout\n"
    assert err.getvalue() == "ordinary stderr\n"


@pytest.mark.parametrize("env", [{"CI": "true"}, {"TERM": "dumb"}, {"GITHUB_ACTIONS": "true"}])
def test_unsupported_terminals(monkeypatch, env):
    tty = _tty(monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with terminal_progress(False):
        report(Activity("Hidden"))
    assert not tty[0].getvalue() and not tty[1].getvalue()


@pytest.mark.parametrize("command", [["search"], ["plan"], ["run"], ["run", "--all"]])
def test_disable_progress_option(command, monkeypatch, tmp_path, exposure_records):
    config, _ = single._case(tmp_path, exposure_records)
    monkeypatch.setattr(cli, "load_discovery_config", lambda _: config.discovery)
    monkeypatch.setattr(cli, "load_retention_policy", lambda _: "all")
    monkeypatch.setattr(cli, "load_write_config", lambda _: config)
    monkeypatch.setattr(cli, "load_batch_config", lambda _: config)
    monkeypatch.setattr(terminal, "_interactive", lambda: pytest.fail("progress was enabled"))

    def fail(*args, **kwargs):
        report(Activity("Hidden"))
        raise OSError("offline [test]")

    for name in ("discover", "prepare_batch", "run_selected_through"):
        monkeypatch.setattr(cli, name, fail)
    result = CliRunner().invoke(cli.app, [*command, "mock.yaml", "--no-progress"])
    assert result.exit_code == 1
    assert "offline [test]" in result.stderr
    assert "Hidden" not in result.output and "\x1b" not in result.output


@pytest.mark.parametrize("failure", [OSError("network down"), KeyboardInterrupt(), None])
def test_request_failure_empty_and_cancel_restore_streams(
    monkeypatch, tmp_path, exposure_records, failure
):
    out, err = _tty(monkeypatch)
    config, _ = single._case(tmp_path, exposure_records)
    monkeypatch.setattr(cli, "load_discovery_config", lambda _: config.discovery)

    class Archive:
        def query_exposures(self, *args):
            if failure:
                raise failure
            return []

    monkeypatch.setattr(query, "MastClient", Archive)
    with pytest.raises(KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else typer.Exit):
        cli.search(tmp_path / "search.yaml")
    assert sys.stderr is err and sys.stdout is out
    text = err.getvalue()
    assert text.index("\x1b[?25l") < text.index("\x1b[?25h")
    if not isinstance(failure, KeyboardInterrupt):
        reason = "network down" if failure else "no matching"
        assert text.index("\x1b[?25h") < text.index(reason)
    else:
        assert text.index("\x1b[?25h") < text.index("Interrupted.")


def test_slow_pipeline_tee_keeps_logs_clean_and_restores_handlers(
    tmp_path, exposure_records, monkeypatch
):
    out, err = _tty(monkeypatch)
    config, discovery = single._case(tmp_path, exposure_records)
    # Register a handler bound before the progress display or pipeline tee.
    logger = logging.getLogger("test-pipeline")
    monkeypatch.setattr(logger, "propagate", False)
    handler = logging.StreamHandler(err)
    monkeypatch.setattr(logger, "handlers", [handler])
    now = [0.0]
    monkeypatch.setattr(terminal, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def pipeline(*args):
        print("pipeline stdout")
        logger.warning("pipeline warning")
        now[0] = 132
        err.refreshed.clear()
        assert err.refreshed.wait(5)
        assert "00:02:12" in err.getvalue()
        single.FakePipeline()(*args)

    with terminal_progress(False):
        result = run_selected_through(
            config,
            discoverer=lambda _: discovery,
            downloader=single.FakeDownloader(),
            detector1_pipeline=pipeline,
            context_resolver=lambda _: "jwst_test.pmap",
        )
    assert handler.stream is err
    assert sys.stdout is out and sys.stderr is err
    assert "pipeline stdout" in out.getvalue() and "\x1b" not in out.getvalue()
    assert "pipeline warning" in err.getvalue() and "Detector1Pipeline" in err.getvalue()
    assert "Segment 1/1" in err.getvalue()
    log = result.segments[0].stage1.log_path.read_text()
    assert "pipeline stdout" in log and "pipeline warning" in log
    assert "\x1b" not in log and "Segment 1/1" not in log


def test_broken_renderer_preserves_work_and_original_error(monkeypatch):
    tty = _tty(monkeypatch)

    def broken(*args):
        raise ValueError("bad display")

    monkeypatch.setattr(Display, "render", broken)
    with pytest.raises(RuntimeError, match="original failure"), terminal_progress(False):
        report(Activity("Starting"))
        print("still working")
        raise RuntimeError("original failure")
    assert tty[0].getvalue() == "still working\n"
    assert tty[1].getvalue().endswith("\x1b[?25h")


@pytest.mark.parametrize("width", [38, 54, 88])
def test_long_labels_remain_bounded_and_literal(width, tmp_path, exposure_records):
    _, discovery = single._case(tmp_path, exposure_records)
    original = discovery.exposures[0]
    exposure = replace(
        original,
        metadata={"targprop": "[link]star\n" + "x" * 200, "proposal_type": "GO"},
        optical_elements="CLEAR;" + "GR700XD" * 40,
    )
    display = Display(0)
    for event in (
        BatchProgress(54, 17, 1, reused=3),
        Branch((exposure,), "stage3"),
        Member(SelectedProduct(discovery.datasets[0], exposure, exposure.products[0]), 1, 3),
        Reused("Stage 1"),
        Activity("Stage 2", "Spec2Pipeline"),
    ):
        display.update(event, 400)
    stream = io.StringIO()
    Console(file=stream, width=width).print(display.render(622, width))
    text = stream.getvalue()
    assert all(len(line) <= width for line in text.splitlines())
    assert len(text.splitlines()) <= 10
    for value in (
        "17/54",
        "1 failed",
        "3 reused",
        "[link]star",
        "Segment 1/3",
        "Reused",
        "00:03:42",
        "Stage 2",
        "00:10:22",
    ):
        assert value in text


def test_narrow_group_keeps_detector_and_nod_and_finishes_cleanly(tmp_path):
    import test_fixedslit as fixed

    _, discovery = fixed._discovery(tmp_path)
    dataset = discovery.datasets[0]
    exposure = dataset.exposures[0]
    selected = SelectedProduct(dataset, exposure, exposure.products[0])
    display = Display(0)
    for event in (
        BatchProgress(54, 17),
        Branch(dataset.exposures, "stage3"),
        Member(selected, 1, 3),
        Reused("raw input"),
        Activity("Stage 1", "Detector1Pipeline"),
    ):
        display.update(event, 1)
    stream = io.StringIO()
    console = Console(file=stream, width=40)
    console.print(display.render(2, 40))
    assert exposure.exposure_id in stream.getvalue()
    assert selected.product.detector in stream.getvalue()
    assert "Input 1/3" in stream.getvalue()
    display.update(Member(), 3)
    display.update(BatchProgress(54, 54), 4)
    with console.capture() as capture:
        console.print(display.render(4, 40))
    text = capture.get()
    assert "Batch finished" in text and "54/54" in text
    assert "Preparing branch" not in text and "raw input" not in text


def test_progress_failure_before_work_or_during_cleanup_preserves_exception(monkeypatch):
    out, err = _tty(monkeypatch)

    def fail(*args):
        raise OSError("display unavailable")

    monkeypatch.setattr(Console, "show_cursor", fail)
    with pytest.raises(ValueError, match="science error"), terminal_progress(False):
        raise ValueError("science error")
    assert sys.stdout is out and sys.stderr is err


def test_interactive_plan_and_redirect_preserve_summary(
    tmp_path, monkeypatch, exposure_records, product_records
):
    out, err = _tty(monkeypatch)
    config, _ = single._case(tmp_path, exposure_records)
    monkeypatch.setattr(cli, "load_discovery_config", lambda _: config.discovery)
    monkeypatch.setattr(cli, "load_retention_policy", lambda _: "all")
    monkeypatch.setattr(
        query, "MastClient", lambda: FakeArchiveClient(exposure_records, product_records)
    )
    monkeypatch.setattr(cli, "console", Console(color_system=None, width=90))
    cli.plan(tmp_path / "simulated.yaml")
    assert "Resolving workspaces" in err.getvalue()
    assert "Preparing reduction plan" in err.getvalue()
    assert "Plan only" in out.getvalue()
    plain = io.StringIO()
    monkeypatch.setattr(sys, "stdout", plain)
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    cli.plan(tmp_path / "simulated.yaml")
    assert plain.getvalue() == out.getvalue()
    assert sys.stderr.getvalue() == ""
    assert not list(tmp_path.iterdir())
