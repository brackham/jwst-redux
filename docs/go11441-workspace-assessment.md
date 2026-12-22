# GO 11441 workspace inventory

These read-only checks compare the legacy Fixed Slit layout with the proposed
[readable workspaces](workspaces.md). Counts describe the files visible at
the time of each check. They do not establish byte integrity or authorize a move.

## October 25, 2026

The original assessment found 54 legacy groups across nine observations.
Each observation had six optical and slit combinations. All 54 latest group
records indicated success, and the resolver matched all 54 legacy locations.
Two older entries retained a historical `running` status.

The preview yielded 54 distinct destinations with no recorded absolute member
paths. With an output root named `go11441`, representative paths were

```text
groups/nirspec-nrs_fixedslit-11441-007-001-28e401a46a8bde55/
  -> obs007-tic49871464/visit001/nirspec-fixedslit/g140h-f100lp-s200a1/seq03102/

groups/nirspec-nrs_fixedslit-11441-007-001-15f51688b5a418e2/
  -> obs007-tic49871464/visit001/nirspec-fixedslit/g235h-f170lp-s200a2/seq03106/
```

The latest successful Stage 3 entries listed 1,080 outputs. All were present
with matching sizes and recorded SHA-256 values. Modification times differed
for 56 files.

## December 22, 2026

The revised CLI identified the same 54 legacy directories. Of those, 22
manifests were cloud-only. The 32 locally readable manifests yielded 32
distinct destinations, all matching the saved October preview. All 32 latest
group records indicated success. The 640 recorded final outputs were present
with matching sizes and recorded SHA-256 values. Modification times differed
for 33 files. The smaller sample precludes a direct comparison of drift counts.

Each of the 32 identifiable groups had at least one cloud-only file. The
preview found 1,057 placeholders among 2,153 files in those groups. Their
identity evidence supported in-place adoption individually. The root as a
whole was blocked for adoption by the unavailable manifests and for relocation
by incomplete local availability.

Neither inventory relocated or adopted any workspace, recomputed science
checksums, changed products or manifests, or ran calibration. A fresh preview
after making the required files local is necessary before migration. The
apply step separately verifies historical file evidence, official associations
and transfer digests.
