# Architecture

## Boundary

`jwst-redux` orchestrates archive retrieval and execution of the official JWST pipeline. It does not
implement an alternative calibration pipeline and should not absorb downstream science analysis.

## Layers

### `mast/`
Discovers exposure-level records/products, filters archive results, and assembles scientific datasets.

### `planning/`
Converts archive/FITS metadata into an explicit reduction plan. This layer decides which official
pipeline classes are appropriate, how products form compatible reduction groups, and when a Stage 3
association is required.

The domain hierarchy is:

```text
Scientific dataset / visit
    -> exposure-level MAST record
        -> segment/product

Scientific dataset
    -> one or more compatible ReductionGroups
```

Scientific dataset identity is observing-mode dependent. NIRISS/SOSS and NIRSpec/BOTS both use the
JWST program, observation, and visit-number metadata through separately registered mode profiles;
`visit_id` is not a universal grouping key. Within a dataset, generic TSO compatibility uses the
observation, target, instrument, exposure type, TSO state, and pipeline path. SOSS adds its optical
elements and subarray. BOTS adds detector, grating, filter, and subarray. A detector-spanning BOTS
exposure is consequently represented by separate reduction branches rather than an association that
mixes NRS1 and NRS2 products.

NIRSpec Fixed Slit registers the same program/observation/visit dataset identity with a non-TSO
pipeline profile. Its compatible groups preserve primary slit, grating/filter, subarray, target,
and visit. Groups coordinate nod dependencies across exposures and both useful detector arrays;
`nrsfss_valid_detector` supplies the official optical-path selection. See
[fixed-slit association policy and validation](fixedslit.md).

### `pipeline/`
Runs the selected `jwst` Pipeline classes with standard defaults plus explicit user overrides. The
implemented write path selects one explicit scientific dataset/exposure, validates its complete
starting-product segment set, and runs its products sequentially through `Detector1Pipeline` and
`Spec2Pipeline`. Resume is per segment. Stage 2 input is resolved from the intact output record of a
successful Stage 1 manifest entry, preserving the provenance link rather than reconstructing a
filename. For these spectroscopic TSO modes, `_calints` is the TSO3 association input while `_x1dints` is a
per-exposure extracted product. Stage 3 resolves one intact `_calints` record per expected selected
segment, constructs a schema-validated official Level-3 association with `jwst.associations`, and
runs `Tso3Pipeline` once per exposure/detector branch. Local BOTS FITS metadata is checked against the
planned instrument, exposure type, detector, grating, filter, and subarray before execution and
association construction. Its resume key includes association content, all member paths, and upstream
Stage-2 run IDs; actual TSO3 outputs are captured rather than assumed.

`ObservingMode` declares TSO state, suffix contracts, association rules, Stage-3 class, and
execution scope. Association pipelines share the manifest executor in `pipeline/workflow.py`
and the Stage-3 runner in `pipeline/runner.py`. Fixed-slit group execution resolves archived
Level-2 members before downloading science, runs all Stage 1 inputs before Spec2, and finishes
Spec3 before group-level retention. New groups use the [native hierarchy](workspaces.md).
Existing groups under `output.root/groups/` remain reusable in place.

### Batch orchestration

Selector-free batch execution first performs the usual read-only discovery and planning, retaining
the `ScienceDataset -> Exposure -> Product -> ReductionGroup` hierarchy. It materializes the existing
selector-scoped write configuration for each planned exposure branch, then runs sequentially to that
branch's resolver-selected endpoint. The batch layer contains no target/program endpoint table: an
F277W branch can complete at Detector1, a single-integration CLEAR branch at Spec2, and a science
time-series branch at TSO3. Existing isolated workspaces/manifests are reused. The default policy
continues after an independent branch failure, preserves successful siblings, returns nonzero at the
end, and lets the next invocation resume incomplete work.

### Terminal progress

`progress.py` defines immutable workflow events. Use `report(Activity(...))` before blocking
work and `report(Reused(...))` only after a successful reuse decision. `Branch` describes the
current exposure or full group. `Member` identifies a segment or the actual science input to a
nod association. An empty `Member()` returns to branch scope before association-wide operations.
`observe(callback)` installs a context-local listener and restores the previous listener on exit.
Library calls have no listener by default. Progress stays out of manifests and resume keys.

`prepare_batch` checks possible reuse for the plan. Runtime checks decide what is actually
reused. `run_batch` reports `BatchProgress` from the prepared branch count and each finished
result. A successful branch counts as reused only when all its calibration stages were skipped,
including the verified retained-endpoint path. QA and retention keep their own status.

`terminal.py` owns the Rich display. The first archive activity renders synchronously. A
four-hertz background refresh updates the spinner and monotonic timers while the caller blocks.
The display uses the original stderr so archive redirection and the pipeline log tee never
capture its frames. Diagnostic writes clear the live region and go to their original streams.
The next refresh redraws the region. The same logging-handler redirection helper is used by
the display and the nested pipeline tee. Wrappers report a non-interactive stream to suppress
competing Astropy animation while retaining Astroquery's streaming download path.

### `workspace.py`
Defines where raw, Stage 1, Stage 2, Stage 3, Stage-3 associations, logs, and manifests live. Each
write workspace has a descriptor separating internal reduction identity from its readable path.
`workspace_paths.py` derives a proposed location without writes. `workspace_records.py` checks
the membership and history of existing locations independently of descriptive aliases. SOSS and
BOTS use per-exposure workspaces. Fixed Slit uses a workspace per compatible group. Discovery/planning, explicit downloads,
batch execution, retention, QA and resume all resolve the same location. Plans include actual
per-branch input/output directories. `migration.py` handles explicitly authorized, journaled legacy
relocation or in-place adoption. See [naming and recovery](workspaces.md).
CRDS cache files remain external infrastructure.

### `qa/`

Creates derived PNG diagnostics under `stage1/qa/`, `stage2/qa/`, and `stage3/qa/`, in product-specific directories.
This layer reads successful official products but is not itself a JWST pipeline step. Its schema version, inputs,
normalization choices, outputs, upstream run IDs, and status are independent manifest entries. QA can be rebuilt
without changing pipeline provenance or causing calibration to rerun.

For SOSS Stage 2 and Stage 3 extracted spectra, QA includes `spectra.png`, `white_light.png`,
`spectroscopic_time_series.png`, `scatter_spectrum.png`, and `point_to_point_difference.png`. The scatter
diagnostic is the per-channel `1.4826 * MAD_t(flux) / abs(median_t(flux))` in ppt. Point-to-point rows are
later-minus-earlier consecutive integrations, normalized by the temporal median and plotted at the later timestamp;
therefore it has one fewer time row than the input.
`white_light.png` uses four rows: the combined available orders, then separate fixed panels for Orders 1, 2,
and 3. Each order keeps the same color in the combined and its individual panel. Stage 2 QA-derived
per-order sums are independently expressed in ppt relative to their finite temporal medians. Stage 3
retains the existing normalization of the official TSO3 per-order white-light products.

Both SOSS and NIRSpec/BOTS extracted-spectrum QA additionally produce
`white_light_quicklook.png` and `white_light_filtered.ecsv`. The quick-look always uses the same
median-zeroed jwst-redux QA curve as the diagnostic path (the robust common mode for BOTS and
separate per-order proxies for SOSS), never the official WhiteLightStep curve. A centered ±10-minute
median/MAD estimate with an 8-sigma threshold rejects a point only when its immediate finite
neighbors on both sides are locally consistent; multi-point events and sustained steps are therefore
preserved by construction. Surviving points are placed into timestamp-derived, unweighted fixed-time
bins (two minutes by default; configure `qa.quicklook.cadence_minutes`). Empty bins are absent and
plot lines break across gaps. The ECSV retains every native integration, original and filtered ppt
values, isolated-outlier and rejection flags, timestamps, and SOSS order identity. These products are
conservative visualization QA, not science-quality detrending or calibrated light curves.

The shared `qa.common.SpectroscopicTimeSeriesConfig` holds the display-only SOSS
spectroscopic-time-series guardrails: finite coverage, relative flux floor, robust scaling percentile, 1–50 ppt
color-range bounds, and the pathological temporal-residual threshold. Its validity mask determines which channels
have a finite, stable enough normalization to display; only invalid samples render neutral gray. The stricter
pathological-variation criterion is preserved as a science-quality classification and annotated without hiding
noisy but mathematically valid channels. Configured per-order wavelength windows determine the displayed spectral
extent independently of either classification. These values are captured in QA provenance and do not alter FITS
products.

NIRSpec/BOTS Stage 2 and Stage 3 use a detector-aware QA implementation. It labels products by
NRS1/NRS2 and grating/filter, plots the native wavelength grid without interpolation, and records a
machine-readable `checks.json`. Shared checks cover output existence, JWST datamodel readability,
integration counts, finite extracted flux and wavelength samples, monotonic wavelength solutions,
and observed coverage. Absolute spectra use wavelength-dependent Astropy spectral-density
equivalencies to produce cgs Fλ. A shared QA-valid channel mask combines finite/DQ-usable coverage,
a finite nonzero temporal median, and conservative robust ensemble tests for catastrophic flux or
variability outliers. The NIRSpec common-mode proxy is the finite-median-centered median of
channel-normalized flux in ppt in both Stage 2 and Stage 3; the official JWST wavelength sum is retained
as a separately scaled diagnostic. Mask counts and a small set of rejected-channel metrics are persisted
in `checks.json`.

### `provenance.py`
Records software, archive identity, CRDS context, inputs, outputs, timing, and status in an atomic JSON
manifest. Pipeline entries also capture the resolved parameter configuration and warning/error
summary from the complete log. Resume requires a matching successful entry and intact outputs;
downstream stages explicitly reference the successful upstream run. `file_identity.py` records
SHA-256 with size/mtime/ctime, avoids repeated hashing with stable metadata, and verifies contents
when timestamps change. Legacy checksum evidence can be imported through an append-only audit
receipt. See [resume behavior](resume.md) for legacy limits and retention checks.

## Non-goals for the first release

- Custom 1/f corrections
- Alternative SOSS or BOTS extraction
- Transit fitting
- Science-quality light-curve analysis or detrending
- Stellar contamination correction
- Instrument-specific science analysis

## Workspace reference audit

The former compatibility digest in `group_workflow.group_workspace_id` remains available
for historical callers. Runtime lookup checks recorded membership and compatibility.
Native program, observation, visit and activity identifiers distinguish branches. The internal
identity also records the exposure and product membership and optical configuration. The old hash
encoded target aliases and omitted explicit membership, so it was neither a stable descriptive label
nor sufficient scientific identity. Historical group IDs and selection `workspace_name` fields remain
provenance identifiers, independent of the directory basename.

Each `ObservingMode` specifies the workspace label and optical fields alongside its existing
compatibility fields and execution scope. Activity labels never split an association pool.

Runtime paths originate from `Workspace`. Downloads, stage executors, associations, logs,
retention and QA retain their relative subfolders. Batch and standalone planning resolve those
same assignments. Local Fixed Slit QA finds both layouts and reads group IDs from manifest entries.
Relocation rebases absolute paths in the manifest and preserves the original manifest bytes.
Relative association members remain valid, preserving association hashes and dependency checks.
File identity verification keeps the existing timestamp/checksum and legacy-retention rules.
