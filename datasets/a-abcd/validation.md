# Validation: a-ABCD

| Field | Value |
|---|---|
| Status | untested |
| Release | — |
| Date | — |
| Subject | — |
| Profile | profile.conf |
| Pipeline version | — |
| Image | — |
| Compared with | — |
| Result | — |

One session (the first subject of OpenNeuro ds004097, `ses-01`) ran end to end on
2026-11-30 with these settings, before this folder existed: every stage completed, and the
connectomes hold no missing values. The pictures in `qc/` are from that run. It used a
profile file that differed from `profile.conf` here in its label, and the pipeline before
the commit that added this folder, so it is not this record: the record is filled in when
the session has run again with this profile and the committed pipeline. No earlier result
of this data exists to compare with.

`python3 tests/check_validation_record.py <run folder> <this file>` checks the record against
the run.
