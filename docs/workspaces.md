# Readable workspaces

New downloads/reductions use this hierarchy below `output.root`:

```text
go11441/obs007-tic49871464/visit001/nirspec-fixedslit/g140h-f100lp-s200a1/seq03102/
  workspace.json
  manifest.json
  raw/
  stage1/
  stage2/associations/
  stage3/associations/
  logs/
```

Other examples (configuration/exposure metadata determines the actual values):

```text
go5799/obs001-toi-3884/visit001/niriss-soss/clear-gr700xd-substrip256/exp00001-seq04101/
go5863/obs002-toi-3884b/visit001/nirspec-bots/g395h-f290lp-sub2048-nrs1/exp00001-seq03101/
go5863/obs002-toi-3884b/visit001/nirspec-bots/g395h-f290lp-sub2048-nrs2/exp00001-seq03101/
go11441/obs203-tic101124928/visit001/nirspec-fixedslit/g395h-f290lp-s200a2/seq03107/
```

`stageN/qa/` remains the QA location. Native FITS filenames are unchanged. An output root already named `go11441`
supplies that program directory, so its observations appear directly below it.
Use a shared parent as the output root for multi-program collections. Changing
`output.root` does not automatically search another root for old products.

## Names and identity

Program numbers are decimal (`go5799`); observation and visit numbers retain at least
three digits. Labels are lowercase ASCII with punctuation/whitespace replaced by
hyphens, at most 64 characters per descriptive component. A consistent, usable
`TARGPROP` proposer name takes precedence over `TARGNAME`; the normalized archive
name is the final fallback. Blank, masked, numeric fill values and common null
placeholders are ignored. Conflicting names at the preferred available level omit
the target label. With no usable label the directory is simply `obs007`.
Target labels never establish scientific identity.

Optical names show SOSS filter/pupil, or NIRSpec grating/filter/slit. Nonstandard
subarrays are included; `FULL` and the usual Fixed Slit `ALLSLITS` are implicit.
BOTS includes its independent detector branch; Fixed Slit keeps the official
multi-detector association together. The `seq` component contains the native
visit-group, parallel-sequence and activity characters (`ggsaa`), including base-36
activities. See the [official filename specification](https://jwst-pipeline.readthedocs.io/en/latest/jwst/data_products/file_naming.html).
Fixed Slit groups are partitioned by native activity as well as compatibility.
An archived association requiring members outside that group still fails closed;
the application never invents background assignments.

`workspace.json` records the full internal reduction identity, an internal digest,
the assigned readable path, and historical provenance labels/IDs where applicable.
The identity includes mode/compatibility, official exposure membership, product
filenames and detector scope, excluding target aliases. Digests are bookkeeping;
they do not appear in ordinary workspace paths. Association roles, archive
revisions, parameters, CRDS context and software are checked separately by the
existing pipeline resume machinery.

Once assigned, paths survive target-alias changes. A compatible Fixed Slit group
can gain nods within the same native sequence: it reuses its location and existing
per-file successes while rechecking the complete updated association membership.
A subset query cannot silently replace a larger assigned group. Reobservations in
another observation (e.g. 103 versus 203), visits, activities, optical paths,
subarrays and BOTS detectors remain separate. Ambiguous duplicate claims and
unresolved readable-name collisions fail with an error instead of merging.

## Existing data: preview, adopt or relocate

Existing hash-named groups and exposure workspaces are located from their recorded
native identity, compatibility and archive membership, not target labels or sizes
alone. Ordinary runs reuse them **in place** and add a descriptor when writing.
No automatic relocation occurs. Historical masked-name repairs retain the existing
FITS-header validation before accepting that particular legacy alias.

These local commands do not query MAST, resolve CRDS, or launch calibration:

```bash
# Read-only report; paths, recorded membership and destination collisions.
jwst-redux migrate-workspaces /path/to/output-root

# Explicitly record assignments at their current locations; no moves.
jwst-redux migrate-workspaces /path/to/output-root --adopt

# Separate explicit authorization to relocate validated workspaces.
jwst-redux migrate-workspaces /path/to/output-root --apply
```

Stop all reducers/QA writers using this root before adoption or relocation. For
Google Drive, allow synchronization to settle and retain a backup first. Preview
of Fixed Slit groups reads manifests and directory metadata, without reading
science pixels or hydrating archive association files. Older exposure manifests
may require a raw FITS header to recover metadata, which a File Provider can
hydrate. Unsupported/incomplete provenance is reported for manual investigation;
leaving such a workspace in place preserves the existing legacy resume route.

Preview checks recorded association member paths; `--apply` additionally inspects
all association documents and symlinks, verifies available historical file
identities, and hashes every transferred file. This can hydrate cloud-only files
and take substantial time. A changed timestamp alone does not invalidate a
recorded SHA-256. A changed legacy timestamp without trustworthy earlier checksum
evidence blocks relocation; use in-place adoption or the trusted-baseline process
in [resume.md](resume.md). Adoption does not bless changed scientific contents.

Relocation uses a same-filesystem, exclusive directory rename (macOS/Linux with
filesystem support), with no copy/delete fallback and no compatibility symlinks.
It never overwrites, merges or deletes a destination. Absolute association member
paths or symlinked content require in-place adoption. Association JSON, FITS,
logs and recorded checksums retain their bytes. Absolute workspace paths in the
manifest are rebased; the original manifest is kept verbatim as
`.manifest-before-relocation.json` and inside the migration journal. Run IDs,
run keys, timestamps and checksum values remain historical. Logs and FITS-embedded
provenance can still mention the old location.

## Interruption recovery

Each move first saves a journal under `output.root/.workspace-migrations/` with
source/destination, the original manifest, assignment and byte-transfer inventory.
Until it is marked complete, normal workspace creation is blocked for that move.
Rerun the **same** `migrate-workspaces ROOT --apply` command. It recognizes whether
the rename already happened, verifies bytes, finishes manifest rebasing and writes
the descriptor. Successfully completed earlier moves are left alone.

Do not remove a pending journal or manually combine directories. If both source
and destination exist, recovery stops. Preserve both and the journal, inspect the
recorded paths/inventory, and restore the unexpected directory from backup or move
it aside before retrying. If neither exists, restore the journal's source tree
from backup before retrying. If a file/manifest changed during interruption, recover
the prepared version from backup; the tool refuses to guess which contents to use.
If the exclusive rename is unsupported and the entire source is still in place
with no destination, `--adopt` explicitly cancels that unstarted move and records
the assignment in place; the cancelled journal remains as an audit. Once the
rename has happened, finish with `--apply` before adopting. The journal and
original manifest provide the information needed for manual rollback, but
automatic rollback/cross-filesystem transfers are not implemented.
