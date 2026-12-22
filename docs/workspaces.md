# Readable workspaces

Use `jwst-redux plan CONFIG.yaml` to see the workspace for each reduction branch
before downloading data. Existing reductions stay in place. To inspect a local
output root without querying MAST or running calibration, use

```bash
jwst-redux migrate-workspaces /path/to/output-root
```

This prints JSON to standard output. It does not write a descriptor, alter
a manifest, download an association or compute checksums.

## How to find a reduction

The first three levels identify the JWST program, observation and visit.
The remaining levels distinguish the observing mode, compatible instrument
configuration and the branch that `jwst-redux` processes together.

```text
go5799/obs001-toi-3884/visit001/niriss-soss/clear-gr700xd-substrip256/exp00001-seq04101/
go5799/obs003-toi-3884/visit001/nirspec-bots/g395h-f290lp-sub2048-nrs1/exp00001-seq04101/
go5799/obs003-toi-3884/visit001/nirspec-bots/g395h-f290lp-sub2048-nrs2/exp00001-seq04101/
go11441/obs007-tic49871464/visit001/nirspec-fixedslit/g140h-f100lp-s200a1/seq03102/
go11441/obs007-tic49871464/visit001/nirspec-fixedslit/g235h-f170lp-s200a2/seq03106/
```

Examples are relative to `output.root`. If that directory is already named
`go11441`, its observations start directly below it. Use a shared parent for
multiple programs. A change to `output.root` does not search other roots.

| Mode | Configuration and branch |
| --- | --- |
| NIRISS/SOSS | Optical elements (filter and pupil), subarray and exposure. Segments of one exposure stay together. |
| NIRSpec/BOTS | Grating, filter, subarray, detector and exposure. Each useful detector has its own calibration and TSO3 association. |
| NIRSpec Fixed Slit | Grating, filter, primary slit and subarray. Compatible nods and useful detectors share one workspace. The archived Level 2 assignments determine backgrounds. |

`FULL` and `ALLSLITS` are implicit. `exp` uses the five-digit exposure number.
`seq` uses the visit group, parallel sequence and base-36 activity from the
[STScI filename specification](https://jwst-pipeline.readthedocs.io/en/latest/jwst/data_products/file_naming.html).
For a group, the first native exposure in sorted order anchors its initial
name. When it starts later than exposure 00001, its number distinguishes
branches in the same sequence, for example `seq0310c-exp00002`.
An activity number imposes no additional constraint on official association
membership. See the [Fixed Slit association policy](fixedslit.md#association-policy).

Each branch contains `raw/`, `stage1/`, `stage2/`, `stage3/`, `logs/`,
`manifest.json` and, after assignment, `workspace.json`. Look under the
relevant stage for `associations/` and `qa/`. Official FITS filenames stay
unchanged. Updated associations can produce new outputs under `revisions/`
while preserving earlier completed products.

## Names, identity and resume

The program is decimal. Observation and visit numbers have three digits.
A usable proposer name (`TARGPROP`) takes precedence over `TARGNAME` and
then the normalized archive label. Blank, masked, numeric-only and common
placeholder values are ignored. Conflicts at the preferred level omit the
label. Labels use lowercase ASCII letters, digits and hyphens, up to 64
characters. With no usable name, the directory is simply `obs007`.

A target may recur in several observations. For example, observations 103
and 203 remain distinct even with the same target name. The descriptor
records the assigned path, scope, native exposure IDs, product filenames,
detector and compatibility fields. The internal digest follows that
membership. Historical group IDs, selectors and original manifest labels
remain available for matching prior runs. New writes record usable target
aliases in the manifest. An alias change alone never renames an assignment.
There is no automatic relabeling command. Keep the assigned name to preserve
recorded paths.

An expanded compatible group keeps its location and rechecks the full
association. Affected downstream stages run again. Intact per-file work
remains reusable. Conflicting claims, incompatible metadata and attempts to
replace a group with a subset stop planning. If two assignments would share
a path, inspect their recorded membership before proceeding.

With `retention: final`, a matching completed endpoint can resume using the
retention record and successful upstream run identities. Changing the
endpoint, membership, parameters, software or CRDS context can require
regenerating deleted intermediates. See [file integrity and resume](resume.md).

## Preview, adopt or relocate

Run the preview on the **same output root used for reduction**, including
any program directory in that setting. Inspect each entry's `old_path`,
`new_path`, native `identity`, `group_id`, file and cloud-only counts, proposed
operation, `can_adopt` and `issues`. A blocked entry can lack a mapping when
its manifest or required FITS metadata is unavailable. A preview does not
certify file integrity. Review the JSON even when the command exits successfully.

Fixed Slit previews read manifests and directory metadata. An older exposure
manifest can require a locally available raw FITS primary header. The tool
checks macOS File Provider's dataless flag before opening a file. Other
providers may expose remote files as ordinary files. Check local availability
and synchronization before proceeding.

Stop reducers and QA writers, let synchronization finish and keep an independent
backup. Choose one of the following **write operations**.

```bash
# Record validated identities in place. Keep all existing directory names.
jwst-redux migrate-workspaces /path/to/output-root --adopt

# Move validated legacy directories and update their recorded paths.
jwst-redux migrate-workspaces /path/to/output-root --apply
```

Adoption only adds a missing descriptor. It can work with offline products
when the identity evidence is local. It does not certify contents or repair
broken references. You can relocate an adopted workspace later. A manifest
at the output root itself can only be adopted. Resolve ambiguous or unavailable
identities before either write operation. The commands operate on the whole
root. One blocked identity can prevent adoption of otherwise eligible entries.

Relocation requires local files. Resolve reported conflicts, locks, partial
transfers, symlinks, missing products or external paths first. If absolute
science paths refer to a former storage root, restore the original layout
from a trusted backup or investigate separately. The tool cannot infer
which copy is authoritative. A changed timestamp can be verified against
an earlier SHA-256. A timestamp change without sufficient historical evidence
can block the move. See [legacy checksum import](resume.md#older-manifests).

Before each move, the tool verifies recorded file identities, validates official
association documents and their members, checks cached archive associations
against recorded digests and hashes every transferred file.
A move uses an exclusive same-filesystem directory rename on supported
macOS and Linux filesystems. There is no copy/delete fallback, merge,
overwrite of a destination or compatibility symlink. Advisory locks cannot
coordinate every cloud client. Keep other writers stopped throughout.

FITS, association and log bytes stay unchanged. Manifest paths within the old
workspace are rebased. The original manifest is retained verbatim in
`.manifest-before-relocation.json` and in the journal. Historical run keys,
IDs, timestamps and checksums are preserved. Logs, generated QA reports and
FITS-embedded history can still mention the old location.

## Recovery and rollback

Each move is journaled separately under `output.root/.workspace-migrations/`.
A later failure can leave earlier moves complete. Rerun the preview, then
repeat the same `--apply` command. It checks the prepared inventory and
whether the rename occurred before finishing the manifest and descriptor.
Normal workspace writes are blocked for a pending move. A completed move
is skipped on retry.

- If an exclusive rename failed and the prepared source is intact with no
  destination, `--adopt` can cancel the unstarted move and record the assignment
  in place. The cancelled journal remains available.
- If both directories exist, preserve both and the journal. Identify the
  unexpected directory and move it aside only after verifying your backup.
  If neither exists, restore the prepared source from backup.
- If contents changed, recover the prepared version before retrying. If the
  rename already happened, finish with `--apply` before attempting adoption.

There is no automatic rollback. To undo a completed move before any further
processing, stop writers, preserve the current tree and journal, and restore
the pre-migration directory and manifest from backup at the recorded old
path. Keep the relocated tree outside the active output root to avoid
duplicate claims. If newer work exists, preserve it separately and reconcile
its provenance before restoring an older manifest. Preview again before use.
