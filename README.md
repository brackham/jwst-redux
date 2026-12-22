# jwst-redux

[![CI](https://github.com/brackham/jwst-redux/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/brackham/jwst-redux/actions/workflows/ci.yml)

`jwst-redux` is a thin orchestration layer around MAST / `astroquery.mast` and the official
STScI `jwst` calibration package.

## Status

`jwst-redux` is early-development research software (`0.1.0.dev0`). Current workflows have been
validated for selected NIRISS/SOSS and NIRSpec/BOTS datasets and one public NIRSpec Fixed Slit
case; interfaces may change. Inspect a
plan before starting a large download or reduction, and validate calibrated products for your own
scientific use.

## Features

- YAML-based target and workflow configuration
- Read-only MAST discovery and reduction planning
- Metadata-based selection of official Detector1, Spec2, TSO3, and Spec3 pipeline paths
- Resumable downloads and calibration runs with recorded provenance
- Derived QA products for inspecting time-series and fixed-slit reductions
- Configurable retention of all products or only raw and final-stage products

## Installation

Python 3.11 or newer is required. The package is not yet distributed on PyPI; install it from
GitHub in an isolated environment:

```bash
git clone https://github.com/brackham/jwst-redux.git
cd jwst-redux
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install .
```

The `jwst` dependency is a substantial scientific software stack. Calibration also requires CRDS
reference data and may download missing files. Configure `CRDS_PATH` and `CRDS_SERVER_URL` using the
[STScI CRDS guidance](https://jwst-pipeline.readthedocs.io/en/stable/jwst/user_documentation/reference_files_crds.html),
and keep the CRDS cache outside this repository.

## Quick start

The included TOI-3884 configuration provides a representative NIRSpec/BOTS example:

```bash
jwst-redux search configs/toi3884-bots-g395h.yaml
jwst-redux plan configs/toi3884-bots-g395h.yaml
jwst-redux run configs/toi3884-bots-g395h.yaml --all
```

`search` and `plan` are read-only: they do not download data, access CRDS, create workspaces, or run
calibration. `run` can download and process large JWST products, so review its plan and the configured
`output.root` first. Example outputs are written below `work/`, which is ignored by Git.

### Terminal progress

`search`, `plan`, and `run` show live progress on stderr in interactive terminals. The spinner
shows elapsed time for the current operation. Dataset, group, and input counters identify the
current item. Use `--no-progress` on any of these commands to disable the display, for example
`jwst-redux plan configs/go11441.yaml --no-progress`. CI, pipes, and redirection of either output
stream disable animation automatically.

`run --all` counts finished branches, including failures, against the prepared plan. Branches
can take very different amounts of time. Reused calibrations count as successes. With the
`stop` policy, later branches remain unattempted. A reused endpoint has passed the workflow's
resume checks even if final retention removed intermediates. QA can still run independently.
Diagnostics remain visible, and each workspace keeps pipeline logs in `logs/` alongside
`manifest.json`.

### Retention and QA

Pipeline products are retained by default. Set `options.retention: final` to remove only recorded
upstream-stage FITS products after the requested endpoint and all enabled QA complete successfully.
Raw inputs, endpoint products, QA, logs, associations, provenance, and unrelated files are retained.

Extracted-spectrum QA also writes `white_light_quicklook.png`, a morphology-focused view of the
jwst-redux QA-derived white-light curve after conservative isolated-integration rejection and
fixed-time binning. The default cadence is two minutes and can be changed without altering any
pipeline product:

```yaml
qa:
  enabled: true
  quicklook:
    cadence_minutes: 2.0
```

The corresponding native-cadence decisions are retained in `white_light_filtered.ecsv`, including
the original and filtered ppt values and rejection flags (plus spectral order for SOSS). This is a
quick-look QA product only: its local filter is intended to suppress obvious isolated failures, not
to detrend transits, flares, stellar variability, ramps, or instrumental baseline changes.

## Supported modes

| Mode | Current scope |
| --- | --- |
| NIRISS/SOSS | Validated workflows for selected time-series datasets through the applicable official pipeline stages and QA |
| NIRSpec/BOTS | Validated workflows for selected bright-object time-series datasets through the applicable official pipeline stages and QA |
| NIRSpec Fixed Slit (`NRS_FIXEDSLIT`) | Official nod-group calibration through Spec3, resume, and combined Stage-3 spectral QA |

For fixed slit, start with `jwst-redux plan configs/public-nirspec-fixedslit.yaml`, then
`jwst-redux run configs/public-nirspec-fixedslit.yaml --all`. This public program 1128 example
uses three S200A1 nods with G235M/F170LP. Stage 2 preserves archived nod/background associations;
Stage 3 uses `Spec3Pipeline`. See [fixed-slit details and validation limits](docs/fixedslit.md).

For all accessible NIRSpec Fixed Slit observations in GO 11441, use the proposal-wide config:

```bash
jwst-redux search configs/go11441.yaml
jwst-redux plan configs/go11441.yaml
jwst-redux run configs/go11441.yaml --all
```

It omits target restrictions and uses automatic stages/CRDS, `overwrite: false`, `retention: final`,
continued processing after branch failures, and enabled Stage-3 QA. Outputs are under `work/go11441`.
Repeat these commands to discover newly available targets and exposures. Completed, matching groups
are reused even after upstream intermediates have been pruned. Changed nod groups refresh official
associations and downstream products; previous completed association products are preserved in place,
with revised outputs under stage-specific `revisions/` directories. The manifest identifies the
current outputs. See [incremental processing details](docs/fixedslit.md#proposal-wide-and-incremental-runs).

For proprietary MAST access, supply `MAST_API_TOKEN` in the process environment using the MyST
account authorized for the program. Never put credentials in YAML or git. Public data need no token.
Per-class `pipeline.class_overrides` supports all four pipelines; existing override fields remain
compatible.

Generate QA for existing fixed-slit reductions, including those completed before QA was supported:

```bash
jwst-redux qa configs/go11441.yaml --all --stage stage3
# Regenerate QA without recalibrating:
jwst-redux qa configs/go11441.yaml --all --stage stage3 --force
```

Set `output.root` in your YAML to the existing reduction directory (including a mounted Google
Drive directory). Fixed-slit batch QA selects recorded local groups using the query filters, without
MAST discovery, downloads, CRDS access, or calibration. It needs only the manifest and its recorded
Stage-3 `_x1d`/`_s2d` pairs. Each pair gets `spectra.png`, `snr_spectrum.png`, `spectrum_2d.png`,
and `checks.json` under `<workspace>/stage3/qa/<x1d-stem>/`. See the
[fixed-slit QA requirements and limitations](docs/fixedslit.md#stage-3-quality-assurance).

The TOI-3884 public example is the NIRSpec/BOTS G395H configuration. See the
[architecture notes](docs/architecture.md) for more detail about design choices and current scope.

For CLEAR NIRISS/SOSS spectra in count-rate units, skip absolute flux calibration with:

```yaml
pipeline:
  spec2_overrides:
    steps:
      photom:
        skip: true
```

With `jwst==3.0.0`, Spec2 disables extraction saving and a skipped `photom` does not save its
result. `jwst-redux` attaches an official stpipe post-hook that saves the existing extracted
model as `_x1dints.fits`, retaining the original units and `S_PHOTOM=SKIPPED`. The hook is inert
for enabled flux calibration and other observing modes. It is recorded in the effective pipeline
parameters. Both legacy per-integration tables and newer vector spectral tables are validated;
F277W SOSS processing still stops after Stage 1.

Rerun the same configuration without overwrite to resume a failed reduction. Intact, matching
Stage 1 successes and completed Stage 2 segments are reused. A missing spectrum requires Stage 2
again: `_calints` does not contain the discarded extraction result, and diagnostic ATOCA spectra
are not interchangeable with the final extracted product. This fix does not recover those
in-memory spectra or require a JWST upgrade.

Timestamp changes in synced directories trigger content verification rather than automatic
recalibration. See [file identities and legacy checksum import](docs/resume.md) for the checks,
retention behavior, and limits of older manifests without recorded hashes.

## Development

The package requires Python 3.11 or newer. CI runs the full suite on Ubuntu with Python 3.11
and 3.12. To reproduce the checks locally, use either version in a fresh virtual environment.

```bash
git clone https://github.com/brackham/jwst-redux.git
cd jwst-redux
python3.12 -m venv .venv  # or python3.11
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
python -m pip check
python -m ruff check .
python -m ruff format --check .
MPLBACKEND=Agg python -m pytest
```

After installation, the tests run offline with synthetic products and checked-in archive
metadata. They require no MAST credentials, private configurations, CRDS cache, or science
data. Tests exercise the official association and Spec2 machinery with local fixtures.

Real-data validation is optional and separate from the test suite. The
[quick start](#quick-start) queries MAST, and calibration can download science products
and CRDS references. Review the plan and choose a separate output directory first.

The project deliberately delegates calibration behavior to the official `jwst` pipelines. Changes
to orchestration behavior should include tests and preserve resumability and provenance.

## Workspace organization

New workspaces use native program/observation/visit directories with readable target,
mode and optical labels, for example
`go11441/obs007-tic49871464/visit001/nirspec-fixedslit/g140h-f100lp-s200a1/seq03102/`.
Existing reductions continue to resume in place. Preview optional migration with
`jwst-redux migrate-workspaces /path/to/output-root`. Relocation requires an
explicit `--apply` action. See [naming, adoption and recovery](docs/workspaces.md).

## License

`jwst-redux` is available under the [MIT License](LICENSE).
