# a-ABCD: a public subject to try

Route `raw`: scanner output in BIDS. The pipeline corrects it.

a-ABCD is "An open-access accelerated adult equivalent of the ABCD Study neuroimaging
dataset" (Rapuano et al., *NeuroImage*, 2022): eight adult volunteers, five sessions each,
scanned on a Siemens Prisma with the ABCD protocol. It is
[OpenNeuro ds004097](https://openneuro.org/datasets/ds004097), under the CC0 licence, so
anyone may download it without an account or an agreement. It is not part of the ABCD
study and holds none of its participants.

Use it to run a real subject before you have data of your own.

## Fetch one session

```bash
bash datasets/a-abcd/download.sh /path/to/IN
```

This takes the first subject of the dataset and its session `ses-01`: the T1w, the DWI and
the first rest run, about 0.4 GB, with `curl`. Another subject or session:
`download.sh IN sub-<label> ses-<label>`.

## Input

```
IN/
  sbci_local.json
  sub-<label>/ses-01/
    anat/  *_T1w.nii.gz  *_T1w.json
    dwi/   *_dwi.nii.gz  *_dwi.bval  *_dwi.bvec  *_dwi.json
    func/  *_task-rest_run-01_bold.nii.gz  *_task-rest_run-01_bold.json
```

JSON fields that are read, with no defaults assumed:

| File | Fields |
|---|---|
| `*_dwi.json` | `PhaseEncodingDirection`, `TotalReadoutTime` |
| `*_bold.json` | `RepetitionTime`, `EffectiveEchoSpacing`, `PhaseEncodingDirection` |

In `sbci_local.json`: `"preprocessing_config": "datasets/a-abcd/profile.conf"` and your
FreeSurfer licence. Leave `distortion_corrected_input` and `bold_topup_fieldmaps` false.

## Acquisition notes

- DWI: 1.7 mm, 140 × 140 × 81 voxels; 7 b0, then b = 500 (6 directions), 1000 (15),
  2000 (15) and 3000 (60), the ABCD scheme. All four shells reach the fODF (multi-shell
  multi-tissue CSD, order 8); the tensor fit uses b = 1000.
- The DWI is acquired in one phase-encoding direction. Synb0-DISCO makes an undistorted b0
  from the T1, then topup and eddy correct the series. The dataset also holds spin-echo
  AP/PA pairs in `fmap/`; this route does not read them, and `download.sh` does not fetch
  them.
- BOLD: TR 0.8 s, 2.4 mm, multiband 6, 383 frames per run. `download.sh` fetches the first rest
  run; with further runs in `func/`, every run is processed. Each run is unwarped with FUGUE, using the field map topup estimated from the DWI. No
  slice-timing correction (`FMRI_STC=none`); FSFast's own motion estimates are the
  regressors.
- The settings are those of [`../abcd/`](../abcd/), whose input is the ABCD study's data
  corrected upstream, but for the route and the motion regressors.

## What a run costs

One session on 16 CPUs took 21 hours and 27 GB of memory at the peak, and wrote 18 GB:
DWI correction 7 h (eddy on CPUs), FreeSurfer 7 h, the SBCI stage 3 h, the rest 4 h.

## Pictures of a finished run

From the session `download.sh` fetches by default, made after the run ended.

| | |
|---|---|
| ![b0 before and after correction](qc/01_dwi_distortion_correction.png) | The first b = 0 as acquired, and after Synb0-DISCO and topup: the frontal stretch is gone. |
| ![FA with the white-matter outline](qc/02_t1_dwi_registration.png) | FA with the outline of the T1's white-matter mask, after the T1 is registered to the DWI. |
| ![FreeSurfer boundaries](qc/03_freesurfer_surfaces.png) | FreeSurfer's pial (red) and white (yellow) boundaries on the skull-stripped T1. |
| ![BOLD before and after correction](qc/04_bold_distortion_correction.png) | The rest run before and after FUGUE. |
| ![The two connectomes](qc/05_connectomes.png) | Structural and functional connectivity on the 5124-vertex grid, left hemisphere first. One rest run of five minutes gives a noisy functional matrix at this resolution. |

## Citing the data

Rapuano, K.M., Conley, M.I., Juliano, A.C., Conan, G.M., Maza, M.T., Woodman, K.,
Martinez, S.A., Earl, E., Perrone, A., Feczko, E., Fair, D.A., Watts, R., Casey, B.J., &
Rosenberg, M.D. (2022). An open-access accelerated adult equivalent of the ABCD Study
neuroimaging dataset (a-ABCD). OpenNeuro, ds004097. doi:10.18112/openneuro.ds004097.v1.1.0
