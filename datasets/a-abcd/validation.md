# Validation: a-ABCD

| Field | Value |
|---|---|
| Status | validated |
| Release | MATLAB-INDEPENDENT |
| Date | 2026-12-06 |
| Subject | one session of OpenNeuro ds004097 (its first subject, `ses-01`) |
| Profile | profile.conf |
| Pipeline version | `octave-release-6cec151@c738e85eda5a` |
| Image | `sbci-full:20261205` |
| Compared with | two earlier runs of the same session: one with the previous image and code, FSFast fitted with MATLAB (December 2026), and one with this image |
| Result | Every stage completed, and the connectomes hold no missing values. Not identical to either earlier run, and not expected to be: see below. Against them, cortical SC r 0.991 and 0.992, FC r 0.980 and 0.983. |

The session runs on the `raw` route, which gives slightly different output on every run,
with the same code, image and inputs: Synb0-DISCO seeds a registration from the clock, and FSL
eddy with 16 threads is not repeatable. The difference grows downstream, because FreeSurfer
runs on the T1 after its registration to the corrected diffusion data, so no FreeSurfer
surface is identical between two runs. The earlier runs give the size of this variation:

| Runs compared | Cortical SC r | FC r | Subcortical SC r | Subcortical-to-surface SC r |
|---|---|---|---|---|
| This run and the run with this image | 0.992 | 0.983 | 0.988 | 0.801 |
| This run and the run with the previous image (MATLAB) | 0.991 | 0.980 | 0.950 | 0.801 |
| Two runs with the previous image | 0.992 | 0.980 | 0.966 | 0.787 |

The change of release, Octave for MATLAB in FSFast included, is smaller than this variation:
on the three datasets corrected upstream (ABCD, HCP Aging, HCP Young Adult), where runs are
repeatable, Octave changes FC by at most 2e-9 and nothing else. The pictures in `qc/` are from an earlier run of this session
(2026-11-30).

`python3 tests/check_validation_record.py <run folder> <this file>` checks the record against
the run.
