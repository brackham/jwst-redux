# GO 11441 read-only migration assessment

Assessment date: 2026-10-25. Source: the existing Google Drive File Provider
`jwst-go-11441_spectral_library/data/go11441` output root.

The inventory found **54 hash-named group workspaces**: six optical/slit groups
in each of observations **007, 026, 107, 113, 114, 119, 120, 124 and 203**.
Every latest group entry records success. A read-only resolver check also matched
all 54 groups back to their current legacy locations. Two older entries still say `running`;
this is historical manifest state, not evidence of a currently active process.
Stop any active reducer/QA writer before applying migration.

The metadata-only preview proposed 54 distinct destinations, with **no destination
collisions or recorded absolute-association-member blockers**. Examples below are
relative to the existing output root:

```text
groups/nirspec-nrs_fixedslit-11441-007-001-28e401a46a8bde55/
  -> obs007-tic49871464/visit001/nirspec-fixedslit/g140h-f100lp-s200a1/seq03102/

groups/nirspec-nrs_fixedslit-11441-007-001-15f51688b5a418e2/
  -> obs007-tic49871464/visit001/nirspec-fixedslit/g235h-f170lp-s200a2/seq03106/
```

Observation 203 remains separate and carries the recorded target label
`tic101124928`. The preview uses recorded target names for these older groups;
new archive discovery prefers usable proposer names. Once an assignment exists,
subsequent alias changes do not rename it.

The latest successful Stage-3 entries reference 1,080 final outputs. All 1,080
are present, match recorded sizes, and have recorded SHA-256 values; 56 have changed
modification timestamps. These are metadata checks, not newly computed science
checksums.

No directories were relocated or adopted, no science files were modified, and no
calibration was launched. This preview is **not** a full integrity certification:
`--apply` must still inspect all association documents/symlinks and verify file
identities and transfer checksums. Cloud timestamp drift or missing legacy checksum
evidence can block that step. In-place reuse/adoption remains available; see
[workspaces.md](workspaces.md) for exact commands and recovery instructions.
