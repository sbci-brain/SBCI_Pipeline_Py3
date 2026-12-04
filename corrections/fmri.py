"""BOLD routes: FUGUE with the DWI field map (`raw`), topup on a spin-echo fieldmap pair
(`corrected_dwi_raw_bold`), or a copy of BOLD corrected upstream (`corrected`)."""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path
from typing import Any, Mapping

from corrections.common import copy_or_convert, missing_commands, nonempty, pe_vector, unwarp_direction
from workflow.planner import (
    SC_ONLY_HINT,
    bold_run_metadata,
    bold_run_tr,
    nifti_shape,
    nifti_volume_count,
    rest_bold_runs,
    run_suffix,
)


def bold_epi_fieldmaps(subject: Path) -> list[tuple[Path, Any, Any]]:
    """BIDS fmap/*_epi images with their JSON PhaseEncodingDirection and TotalReadoutTime."""
    maps = []
    for image in sorted(subject.glob("fmap/*_epi.nii*")):
        sidecar = image.with_name(re.sub(r"\.nii(\.gz)?$", ".json", image.name))
        meta = json.loads(sidecar.read_text(encoding="utf-8-sig")) if sidecar.is_file() else {}
        maps.append((image, meta.get("PhaseEncodingDirection"), meta.get("TotalReadoutTime")))
    return maps


def _intended_for(image: Path) -> list[str] | None:
    """The run names a fieldmap's BIDS IntendedFor lists, without extension; None if it lists none."""
    sidecar = image.with_name(re.sub(r"\.nii(\.gz)?$", ".json", image.name))
    value = json.loads(sidecar.read_text(encoding="utf-8-sig")).get("IntendedFor") if sidecar.is_file() else None
    if not value:
        return None
    return [_stem(Path(str(item)).name) for item in ([value] if isinstance(value, str) else value)]


def _stem(name: str) -> str:
    return re.sub(r"\.nii(\.gz)?$", "", name)


def _rest_runs(work_subject: Path) -> list[Path]:
    """Every rest run, in run order. FSFast applies one TR to all runs, so mixed TRs are refused."""
    runs = rest_bold_runs(work_subject)
    if not runs or not nonempty(runs[0]):
        # A job submitted without a preflight stops here; the message names the way on, as the preflight's does.
        raise RuntimeError(f"fMRI correction requires a non-empty resting-state BOLD BIDS input. {SC_ONLY_HINT}")
    empty = [run.name for run in runs if not nonempty(run)]
    if empty:
        raise RuntimeError("Resting-state runs are empty: " + ", ".join(empty))
    trs = [bold_run_tr(run) for run in runs]
    if len({round(tr, 6) for tr in trs if tr is not None}) > 1:
        raise RuntimeError(
            "Resting-state runs have different TRs ("
            + ", ".join(f"{run.name}: {tr}" for run, tr in zip(runs, trs)) + "); FSFast needs one TR."
        )
    return runs


def _bold_topup_actions(
    work_subject: Path, runs: list[Path], commands: Mapping[str, str | None],
) -> list[list[str]]:
    """Raw BOLD with a spin-echo EPI pair in fmap/ (e.g. the SMS protocol): topup once on the pair,
    then applytopup on every rest run with the row of that run's own phase-encoding direction."""
    fieldmaps = bold_epi_fieldmaps(work_subject)
    directions = {pe for _, pe, _ in fieldmaps}
    run_pes = []
    for run in runs:
        pe = bold_run_metadata(run).get("phaseEncodingDirection")
        if not pe:
            raise RuntimeError(f"{run.name}: PhaseEncodingDirection is missing from its JSON; it is never taken from another run.")
        run_pes.append(pe)
    if (len(fieldmaps) != 2 or len(directions) != 2 or any(pe not in directions for pe in run_pes) or any(
            isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0 for _, _, t in fieldmaps)):
        raise RuntimeError(
            "workflow.bold_topup_fieldmaps needs exactly two fmap/*_epi images with opposite "
            "PhaseEncodingDirection (one matching each rest run's) and a TotalReadoutTime in each JSON."
        )
    # One pair per folder. A pair that names its runs (BIDS IntendedFor) must name every run it
    # would correct: HCP-YA's REST2 runs, from the second day, need their own pair.
    for image, _, _ in fieldmaps:
        intended = _intended_for(image)
        unnamed = [run.name for run in runs if intended is not None and _stem(run.name) not in intended]
        if unnamed:
            raise RuntimeError(
                f"{image.name} is not IntendedFor {', '.join(unnamed)}: one fmap/ pair corrects every rest run, "
                "so give the folder only the runs this pair was acquired for."
            )
    shapes = {nifti_shape(path) for path in (*runs, *(image for image, _, _ in fieldmaps))}
    if None not in shapes and len(shapes) > 1:
        raise RuntimeError("The fmap/ EPI pair and every rest run must share one voxel grid for applytopup.")
    missing = missing_commands(commands, ("fslmerge", "topup", "applytopup"))
    if missing:
        raise RuntimeError("Missing fMRI-correction commands: " + ", ".join(missing))
    out = work_subject / "fmri"
    out.mkdir(parents=True, exist_ok=True)
    pair = out / "se_epi_pair.nii.gz"
    acqparams = out / "se_epi_acqparams.txt"
    # topup needs one acqparams row per volume, and an image may hold several (HCP-YA's hold 3).
    volumes = [nifti_volume_count(image) or 1 for image, _, _ in fieldmaps]
    acqparams.write_text("".join(f"{' '.join(pe_vector(pe))} {readout:.9g}\n" * n for (_, pe, readout), n in zip(fieldmaps, volumes)), encoding="ascii")
    # applytopup reads the row of the first volume acquired with the run's phase encoding.
    first_row = {pe: 1 + sum(volumes[:i]) for i, (_, pe, _) in enumerate(fieldmaps)}
    # b02b0.cnf subsamples by 2, which needs an even grid; b02b0_1.cnf does not subsample.
    shape = next(iter(shapes))
    config = "b02b0.cnf" if shape is not None and all(n % 2 == 0 for n in shape) else "b02b0_1.cnf"
    actions = [
        [str(commands["fslmerge"]), "-t", str(pair), *(str(image) for image, _, _ in fieldmaps)],
        [str(commands["topup"]), f"--imain={pair}", f"--datain={acqparams}", f"--config={config}", f"--out={out / 'topup_bold'}", f"--iout={out / 'se_epi_unwarped'}", f"--fout={out / 'field_hz_bold'}", "--verbose"],
    ]
    for index, (run, pe) in enumerate(zip(runs, run_pes), start=1):
        suffix = run_suffix(index)
        bold = out / f"bold{suffix}.nii.gz"
        copy_or_convert(run, bold, commands)
        actions.append([str(commands["applytopup"]), f"--imain={bold}", f"--inindex={first_row[pe]}", f"--datain={acqparams}", f"--topup={out / 'topup_bold'}", "--method=jac", f"--out={out / f'bold_distcorr{suffix}'}"])
    return actions


def build_fmri_correction_actions(
    work_subject: Path,
    commands: Mapping[str, str | None],
    workflow: Mapping[str, Any] | None = None,
) -> list[list[str]]:
    """Every rest run is corrected on every route: run 1 -> fmri/bold_distcorr.nii.gz,
    run N -> fmri/bold_distcorr_run-NN.nii.gz, which FSFast and the SBCI stage join."""
    runs = _rest_runs(work_subject)
    # Checked before distortion_corrected_input: SMS-style data has upstream-corrected DWI
    # but raw BOLD with its own spin-echo fieldmap pair.
    if (workflow or {}).get("bold_topup_fieldmaps") is True:
        return _bold_topup_actions(work_subject, runs, commands)
    if (workflow or {}).get("distortion_corrected_input") is True:
        for index, run in enumerate(runs, start=1):
            stem = f"bold_distcorr{run_suffix(index)}"
            copy_or_convert(run, work_subject / "fmri" / f"{stem}.nii.gz", commands)
            # The run's own motion estimates, for FMRI_MOTION_REGRESSORS=tsv (step 5).
            motion = run.with_name(re.sub(r"_bold\.nii(\.gz)?$", "_motion.tsv", run.name))
            if nonempty(motion):
                shutil.copy2(motion, work_subject / "fmri" / f"{stem}_motion.tsv")
        return []
    # FUGUE with the DWI field map, each run with its own echo spacing and direction.
    settings = []
    for run in runs:
        metadata = bold_run_metadata(run)
        spacing = metadata.get("effectiveEchoSpacing")
        if not isinstance(spacing, (int, float)) or isinstance(spacing, bool) or spacing <= 0:
            raise RuntimeError(
                f"BOLD EffectiveEchoSpacing must be present in BIDS JSON ({run.name}); "
                "no default is used and none is taken from another run."
            )
        settings.append((run, spacing, unwarp_direction(metadata.get("phaseEncodingDirection"))))
    required = ("fslmaths", "bet", "flirt", "fugue")
    missing = missing_commands(commands, required)
    if missing:
        raise RuntimeError("Missing fMRI-correction commands: " + ", ".join(missing))
    dwi = work_subject / "dwi"
    field = dwi / "field_hz.nii.gz"
    hifi = dwi / "hifi_b0.nii.gz"
    if not nonempty(field) or not nonempty(hifi):
        raise RuntimeError("Validated DWI field_hz.nii.gz and hifi_b0.nii.gz are required; uncorrected fallback is disabled.")
    out = work_subject / "fmri"
    out.mkdir(parents=True, exist_ok=True)
    actions: list[list[str]] = []
    for index, (run, spacing, unwarp) in enumerate(settings, start=1):
        s = run_suffix(index)
        bold = out / f"bold{s}.nii.gz"
        copy_action = copy_or_convert(run, bold, commands)
        if copy_action:
            actions.append(copy_action)
        mean, brain, mask = out / f"mean_bold{s}.nii.gz", out / f"mean_bold_brain{s}.nii.gz", out / f"mean_bold_brain{s}_mask.nii.gz"
        field_fmri, field_rads, to_fmri = out / f"field_hz_fmri{s}.nii.gz", out / f"field_rads_fmri_smooth{s}.nii.gz", out / f"b0_to_fmri{s}.mat"
        actions.extend([
            [str(commands["fslmaths"]), str(bold), "-Tmean", str(mean)],
            [str(commands["bet"]), str(mean), str(brain), "-m", "-f", "0.30"],
            [str(commands["flirt"]), "-in", str(hifi), "-ref", str(mean), "-out", str(out / f"b0_in_fmri_space{s}.nii.gz"), "-omat", str(to_fmri), "-dof", "6", "-cost", "normcorr", "-searchrx", "-10", "10", "-searchry", "-10", "10", "-searchrz", "-10", "10"],
            [str(commands["flirt"]), "-in", str(field), "-ref", str(mean), "-out", str(field_fmri), "-init", str(to_fmri), "-applyxfm", "-interp", "trilinear"],
            # topup --fout writes Hz; fugue --loadfmap reads rad/s, hence x 2*pi.
            [str(commands["fslmaths"]), str(field_fmri), "-s", "1.5", "-mul", repr(2 * math.pi), str(field_rads)],
            [str(commands["fugue"]), f"--loadfmap={field_rads}", f"--dwell={spacing:.9g}", "-i", str(bold), f"--mask={mask}", f"--unwarpdir={unwarp}", "-u", str(out / f"bold_distcorr{s}.nii.gz"), "--verbose"],
        ])
    return actions
