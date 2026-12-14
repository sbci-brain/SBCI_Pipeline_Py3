#!/usr/bin/env python3
"""What the pipeline decides for a run without workflow.sc_only, as one JSON value.

tests/test_sc_only.py compares it with tests/ordinary_run_baseline.json. That file was written
by running this one on the code as it was before SC-only runs existed, so the comparison shows
that SC-only runs changed nothing of an ordinary run: its plan at every point of a run, its
stage list, every command with its working folder and settings, every stage fingerprint, the
SBCI steps, and what the job script calls, prints and records.

To write the baseline again, copy this file into a checkout of that earlier code and run

    python3 -B tests/ordinary_run_snapshot.py > ordinary_run_baseline.json

It therefore uses nothing the earlier code lacks. It needs Linux and bash, like the pipeline.
The subjects are made-up files: headers and text, no image data.

Since 2026-12-04 the made-up images carry an sform (stored LAS) and the corrected DWI a real
header, because the prepare step reads the DWI's storage order (workflow/gradient_orientation.py).
The baseline was then written again as above, in a checkout of 07dbac7; the runs of f110372 and
of the fix gave the same record byte for byte. Only the input fingerprints changed.

Since the Octave release (2026-12-05) the baseline also holds, in versions.json of each job,
`"fsfast_engine": "octave"`, and a machine without the fMRI tools is told it lacks octave-cli
where it was matlab. The made-up machine has both engines, so the record of 07dbac7 is unchanged
by that; the baseline is this code's record without the re-planning step, and differs from the
one before in those lines only.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import image_fixture  # noqa: E402
from workflow import local_pipeline  # noqa: E402
from workflow.orchestration import build_orchestration_plan  # noqa: E402
from workflow.planner import STAGE_COMMANDS, inventory_subject, plan_workflow  # noqa: E402
from workflow.preprocessing_executor import _action_fingerprint, execute_prepare_data  # noqa: E402
from workflow.workflow_executor import (  # noqa: E402
    _stage_fingerprint,
    execute_workflow_stage,
    sbci_stage_config,
    stage_output_paths,
)

SUBJECT = "sub-001"
PROFILE = "datasets/adni/profile.conf"
# Both of FSFast's engines too: the code before 2026-12-05 listed matlab under fsfast, the code
# after takes octave-cli or matlab by the profile, so the machine is the same for both.
COMMANDS = {name: f"/mock/bin/{name}" for names in (*STAGE_COMMANDS.values(), ("octave-cli", "matlab")) for name in names}
COMMANDS.update({name: f"/mock/bin/{name}" for name in ("bash", "synb0", "fslchfiletype", "docker")})
PREPROCESSING = ("dwi_correction", "fmri_correction", "prepare_data", "t1_dwi_registration",
                 "freesurfer", "fodf_tissue", "fsfast")
# The settings a stage script is started with, besides its command line.
STAGE_SETTINGS = ("SBCI_CONFIG", "CYBERNEURO_WORK_SUBJECT", "FS_LICENSE", "SH_ORDER", "FMRI_TR", "FMRI_NSKIP")
DIRECTIONS = 30


def nifti_header(volumes: int = 1, tr: float = 0.0) -> bytes:
    """A NIfTI-1 header and no data, stored LAS (by its sform), as converters write one."""
    header = bytearray(352)
    struct.pack_into("<i", header, 0, 348)
    struct.pack_into("<8h", header, 40, 4 if volumes > 1 else 3, 4, 4, 4, volumes, 1, 1, 1)
    struct.pack_into("<8f", header, 76, 1, 2, 2, 2, tr, 0, 0, 0)
    header[123] = 2 | 8  # millimetres and seconds
    struct.pack_into("<h", header, 254, 1)  # sform_code
    struct.pack_into("<12f", header, 280, -2, 0, 0, 0, 0, 2, 0, 0, 0, 0, 2, 0)
    header[344:348] = b"n+1\0"
    return bytes(header)


def nifti(path: Path, volumes: int = 1, tr: float = 0.0) -> None:
    """Uncompressed, so that its bytes are the same everywhere."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(nifti_header(volumes, tr))


def gradients() -> tuple[str, str]:
    """One b = 0 volume and DIRECTIONS directions at b = 1000 on a half sphere (.bval, .bvec)."""
    vectors = [(0.0, 0.0, 0.0)]
    for index in range(DIRECTIONS):
        z = (index + 0.5) / DIRECTIONS
        radius, angle = math.sqrt(1 - z * z), index * math.pi * (3 - math.sqrt(5))
        vectors.append((radius * math.cos(angle), radius * math.sin(angle), z))
    bval = " ".join(["0"] + ["1000"] * DIRECTIONS) + "\n"
    bvec = "".join(" ".join(f"{vector[axis]:.6f}" for vector in vectors) + "\n" for axis in range(3))
    return bval, bvec


def raw_subject(folder: Path, bold: bool = True) -> Path:
    """A raw BIDS subject: T1w, single-shell DWI with its sidecars and, with `bold`, a rest run."""
    subject = folder / SUBJECT
    bval, bvec = gradients()
    nifti(subject / "anat" / f"{SUBJECT}_T1w.nii")
    nifti(subject / "dwi" / f"{SUBJECT}_dwi.nii", volumes=DIRECTIONS + 1)
    (subject / "dwi" / f"{SUBJECT}_dwi.bval").write_text(bval, encoding="ascii")
    (subject / "dwi" / f"{SUBJECT}_dwi.bvec").write_text(bvec, encoding="ascii")
    (subject / "dwi" / f"{SUBJECT}_dwi.json").write_text(
        json.dumps({"PhaseEncodingDirection": "j-", "TotalReadoutTime": 0.05}), encoding="utf-8")
    if bold:
        nifti(subject / "func" / f"{SUBJECT}_task-rest_bold.nii", volumes=10, tr=3.0)
        (subject / "func" / f"{SUBJECT}_task-rest_bold.json").write_text(json.dumps(
            {"RepetitionTime": 3.0, "EffectiveEchoSpacing": 0.0005, "PhaseEncodingDirection": "j-"}), encoding="utf-8")
    return subject


class StageRunner:
    """In place of the tools: notes each command a stage starts and leaves the stage's files."""

    def __init__(self, stage: str, work_subject: Path, corrected: bool = False) -> None:
        self.stage, self.work_subject, self.corrected, self.calls = stage, work_subject, corrected, []

    def __call__(self, argv, cwd, log_path, environment=None) -> int:
        settings = {key: environment[key] for key in STAGE_SETTINGS if key in environment} if environment else {}
        self.calls.append({"argv": list(argv), "cwd": str(cwd), "settings": settings})
        bval, bvec = gradients()
        text = {"flip_x.bval": bval, "flip_x.bvec": bvec, "eddy_corrected_data.eddy_rotated_bvecs": bvec}
        for path in stage_output_paths(self.stage, self.work_subject, self.corrected).values():
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                continue
            if path.name == "eddy_corrected_data.nii.gz":  # the prepare step reads its header
                path.write_bytes(gzip.compress(nifti_header(DIRECTIONS + 1), mtime=0))
            else:
                path.write_text(text.get(path.name, "made-up\n"), encoding="ascii")
        if self.stage == "t1_dwi_registration":  # what the fODF stage reads its shells and directions from
            diffusion = self.work_subject / "dwi_pipeline" / "diffusion"
            (diffusion / "fodf.bval").write_text(bval, encoding="ascii")
            (diffusion / "fodf.bvec").write_text(bvec, encoding="ascii")
        return 0


def plan_summary(plan: dict[str, Any], blockers: bool = True) -> dict[str, Any]:
    summary = {"readyToRun": plan["readyToRun"], "stages": [[row["id"], row["state"]] for row in plan["stages"]]}
    if blockers:
        summary["blockers"] = plan["blockers"]
    return summary


def stage_runs(root: Path, workflow: dict[str, Any], stages: tuple[str, ...] = PREPROCESSING,
               bold: bool = True) -> dict[str, Any]:
    """Every preprocessing stage of one run in turn, the way the driver calls them: the plan
    before each stage, the commands the stage starts, and the marker it leaves.

    The record of an ordinary run is made with the defaults. The SC-only tests call it with
    that run's own `stages` and settings, to set its stages beside these."""
    subject = raw_subject(root / "in", bold=bold)
    out = root / "out"
    work_subject = out / "files" / "preprocessing_work" / SUBJECT
    corrected = workflow.get("distortion_corrected_input") is True
    sc_only = {"sc_only": True} if workflow.get("sc_only") is True else {}
    record: dict[str, Any] = {"plans": {}, "stages": {}}

    def plan_now() -> dict[str, Any]:
        inventory = inventory_subject(work_subject if work_subject.is_dir() else subject, **sc_only)
        return plan_summary(plan_workflow(inventory, command_paths=COMMANDS, synb0_configured=True,
                                          distortion_corrected_input=corrected, **sc_only))

    for stage in stages:
        record["plans"][f"before {stage}"] = plan_now()
        runner = StageRunner(stage, work_subject, corrected and stage in ("dwi_correction", "fmri_correction"))
        if stage == "prepare_data":
            result = execute_prepare_data(subject, out, COMMANDS, runner=runner)
            fingerprint = _action_fingerprint
        else:
            result = execute_workflow_stage(stage, subject, out, COMMANDS, workflow, runner=runner, parameters={})
            fingerprint = _stage_fingerprint
        marker = json.loads(Path(result["marker"]).read_text(encoding="utf-8"))
        record["stages"][stage] = {
            "state": result["state"],
            "commands": marker["commands"],
            "started": runner.calls,
            "sourceFingerprint": marker["sourceFingerprint"],
            "markerFingerprintIsOfItsCommands": marker["actionFingerprint"] == fingerprint(marker["commands"]),
            "distortionCorrectedInput": marker.get("distortionCorrectedInput"),
        }
    record["plans"][f"after {stages[-1]}"] = plan_now()
    inventory = inventory_subject(work_subject, **sc_only)
    record["inventoryAfterPreprocessing"] = {key: inventory[key] for key in
                                             ("completed", "sbciReady", "pscReady", "inputLevel", "completedConnectivity")}
    return record


def plans(root: Path) -> dict[str, Any]:
    """plan_workflow on subjects at other points than a run's own: nothing done, no commands,
    the optional settings, no BOLD, and the two layouts of finished results."""
    subject = raw_subject(root / "in")
    inventory = inventory_subject(subject)
    record = {
        "inventory": inventory,
        "ready": plan_workflow(inventory, command_paths=COMMANDS, synb0_configured=True),
        "no commands": plan_workflow(inventory, command_paths={}),
        "with psc": plan_workflow(inventory, command_paths=COMMANDS, synb0_configured=True, run_psc=True),
        "corrected input": plan_workflow(inventory, command_paths=COMMANDS, distortion_corrected_input=True),
        "no resume": plan_workflow(inventory, command_paths=COMMANDS, synb0_configured=True, resume=False),
    }
    # Where the BOLD is missing, the blocker's text names the SC-only setting since that setting
    # exists (tested by itself); the stage rows and the other blockers are what they were.
    no_bold = plan_workflow(inventory_subject(raw_subject(root / "no_bold", bold=False)),
                            command_paths=COMMANDS, synb0_configured=True)
    record["no bold"] = {"stages": no_bold["stages"], "readyToRun": no_bold["readyToRun"],
                         "other blockers": [row for row in no_bold["blockers"] if "BOLD" not in row["message"]]}
    for name, files in (("final sc and fc", ("smoothed_sc_avg_0.005_ico4.mat", "fc_avg_ico4.mat")),
                        ("final sc alone", ("smoothed_sc_avg_0.005_ico4.mat",))):
        session = root / name.replace(" ", "_") / SUBJECT
        for file in files:
            (session / "psc_sbci_final_files" / "sbci_connectome").mkdir(parents=True, exist_ok=True)
            (session / "psc_sbci_final_files" / "sbci_connectome" / file).write_text("made-up\n", encoding="ascii")
        found = inventory_subject(session)
        record[name] = {"completed": found["completed"], "inputLevel": found["inputLevel"],
                        "plan": plan_summary(plan_workflow(found, command_paths={}), blockers=False)}
    return record


def sbci_steps(root: Path) -> dict[str, Any]:
    """The SBCI stage: the steps it starts for each workflow.stages, and what it then asks for."""
    record: dict[str, Any] = {}
    for stages in ("all", "tractography", "fc", "preprocess"):
        structural, functional = local_pipeline.requested_sbci_steps({"stages": stages})
        started = []

        def run_stage(name, command, cwd, environment, logs):
            started.append([name, list(command), str(cwd)])
            return {"name": name, "exitCode": 0, "elapsedSeconds": 0.0, "log": ""}

        out = root / f"sbci_{stages}"
        with mock.patch.object(local_pipeline, "materialize_c3_main"), \
                mock.patch.object(local_pipeline, "start_work_tree") as start, \
                mock.patch.object(local_pipeline, "run_stage", side_effect=run_stage), \
                mock.patch.object(local_pipeline, "available_cpus", return_value=1):
            _, connectivity = local_pipeline.execute_local(
                ROOT, root / "ready" / SUBJECT, out, dict(local_pipeline.DEFAULT_PARAMETERS), Path("/mock/bin/python3"),
                functional=functional, structural=structural)
        # The results it asks for before it reports completion (none are there: nothing ran).
        wanted = local_pipeline.validate_connectivity(
            connectivity, local_pipeline.DEFAULT_PARAMETERS, Path("/mock/bin/python3"),
            structural=structural, functional=functional) if structural or functional else {}
        record[stages] = {
            "structural": structural, "functional": functional, "started": started,
            "keepExistingTree": start.call_args.kwargs["keep_existing"],
            "generatedConfig": (out / "files" / "generated_sbci_config").read_text(encoding="utf-8"),
            "asksFor": {key: wanted.get(key) for key in ("expected", "ready", "message")},
            "stageConfig": sbci_stage_config({"workflow": {"stages": stages, "preprocessing_config": PROFILE}}),
        }
    record["stageConfig of an empty configuration"] = sbci_stage_config({})
    return record


def driver_inspect(root: Path, workflow: dict[str, Any]) -> dict[str, Any]:
    """run_pipeline.py's own plan for a raw subject (mode inspect), with every command found."""
    subject = raw_subject(root / "in")
    (root / "in" / "sbci_local.json").write_text(json.dumps(
        {"schema_version": "1.0", "mode": "inspect", "approved": False, "workflow": workflow}), encoding="utf-8")
    runtime = {"commands": COMMANDS, "synb0": {"status": "configured"}, "freesurferLicense": workflow["freesurfer_license"]}
    with mock.patch.object(local_pipeline, "probe_commands", return_value=runtime), \
            mock.patch.object(local_pipeline, "runtime_probe", return_value={"ready": True}), \
            contextlib.redirect_stdout(io.StringIO()):
        code = local_pipeline.main(["--input", str(root / "in"), "--output", str(root / "out")])
    manifest = json.loads((root / "out" / "local_adapter_manifest.json").read_text(encoding="utf-8"))
    plan = manifest["workflow"]["plan"]
    return {
        "exitCode": code, "status": manifest["status"], "issues": manifest["issues"], "plan": plan,
        "executor": manifest["workflow"]["executor"], "inputRoute": manifest["workflow"]["inputRoute"],
        "orchestration": manifest["workflow"]["orchestration"],
        "orchestration when SBCI is next": build_orchestration_plan(
            subject, {}, {"stages": [{"id": "sbci", "state": "pending"}]}, {}),
    }


# ---- The job script, run as it runs inside the image, with a stand-in for run_pipeline.py ----

DRIVER = r'''#!/usr/bin/env python3
"""Stand-in for run_pipeline.py: keeps the driver's contract with the job script (one stage per
call in mode preprocess, nothing in mode inspect, a manifest with the plan) and runs no tool."""
import argparse, json, os
from pathlib import Path

ORDER = ["dwi_correction", "fmri_correction", "prepare_data", "t1_dwi_registration", "freesurfer",
         "fodf_tissue", "fsfast", "sbci"]
parser = argparse.ArgumentParser()
parser.add_argument("--input")
parser.add_argument("--output")
parser.add_argument("--state-from")  # the preflight's, since 20261204b; this stand-in plans from its own record
args = parser.parse_args()
inp, out = Path(args.input), Path(args.output)
config = json.loads((inp / "sbci_local.json").read_text())
workflow = config.get("workflow") or {}
mode, stages, sc_only = config.get("mode"), workflow.get("stages", "all"), workflow.get("sc_only") is True
subject = sorted(path.name for path in inp.iterdir() if path.is_dir())[0]
run = out.parent if out.name in ("sbci_output", "inspect") else out
with (run / "driver_calls.jsonl").open("a") as calls:
    calls.write(json.dumps({"input": inp.name if inp.name.startswith(("sbci_", "inspect_")) else "IN",
                            "output": out.name if out != run else "OUT", "mode": mode, "stages": stages,
                            "sc_only": sc_only}) + "\n")
order = [stage for stage in ORDER if not (sc_only and stage in ("fmri_correction", "fsfast"))]
state = run / "driver_done.json"
done = json.loads(state.read_text()) if state.is_file() and out.name != "inspect" else []
execution, status, code = None, "completed_local_workflow_plan", 0
out.mkdir(parents=True, exist_ok=True)
if os.environ.get("DRIVER_WAITS") and mode == "preprocess" and out.name != "sbci_output":
    # A stage under way when the job is cancelled: stop on SIGTERM as the pipeline does.
    import signal, time
    def stop(signum, frame):
        (run / "driver_got_sigterm").write_text("")
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    (run / "driver_waiting").write_text("")
    time.sleep(60)
if out.name == "sbci_output" and os.environ.get("DRIVER_FAILS_AT") == "sbci":
    # As the driver does when its checks of the subject stop the SBCI stage: nothing runs, exit 0.
    done = [stage for stage in order if stage != "sbci"]
    status = "documented_blocked_local_preflight"
elif out.name == "sbci_output":
    connectome = out / "files" / "work" / subject / "dwi_pipeline" / "sbci_connectome"
    connectome.mkdir(parents=True, exist_ok=True)
    made = []
    if stages in ("all", "tractography"):
        made += ["smoothed_sc_avg_0.005_ico4.mat", "sub_sc_avg_0.005_ico4.mat"]
    if stages in ("all", "fc") and not sc_only:
        made += ["fc_avg_ico4.mat"]
    for name in made:
        (connectome / name).write_text("made-up\n")
    done = [stage for stage in order if stage != "sbci"]
    execution, status = {"stage": "sbci", "state": "complete"}, "completed_official_runtime"
elif mode == "preprocess":
    following = next(stage for stage in order if stage not in done)
    if following == "sbci":  # the job script must never ask for this: SBCI has its own call
        (run / "SBCI_STARTED_BY_A_PREPROCESSING_CALL").write_text("")
    elif following == os.environ.get("DRIVER_FAILS_AT"):
        execution, status, code = {"stage": following, "state": "failed_command"}, "failed_preprocessing_stage", 1
    else:
        done.append(following)
        state.write_text(json.dumps(done))
        (out / "files" / "preprocessing_work" / subject).mkdir(parents=True, exist_ok=True)
        execution, status = {"stage": following, "state": "complete"}, "completed_preprocessing_stage"
plan = {"readyToRun": True, "blockers": [], "warnings": [],
        "stages": [{"id": stage, "state": "complete" if stage in done else "pending"} for stage in order]}
if sc_only:
    plan.update(scOnly=True, scOnlyNote="SC-only run (stand-in driver).")
if os.environ.get("DRIVER_STALE") and mode == "inspect":  # as the driver plans a setting changed since a stage ran
    plan.update(readyToRun=False, blockers=[{"stage": "input", "code": "stale_stage", "message": "fodf_tissue changed."}])
manifest = {"status": status, "issues": [], "workflow": {"plan": plan, "execution": execution}}
(out / "local_adapter_manifest.json").write_text(json.dumps(manifest))
raise SystemExit(code)
'''


def job_folder(temp: Path, pipeline: Path = ROOT) -> Path:
    """A pipeline folder for the job script: `pipeline`'s own files, and DRIVER as run_pipeline.py."""
    folder = temp / "pipeline"
    if not folder.is_dir():
        folder.mkdir(parents=True)
        for name in ("workflow", "corrections", "datasets", "pipeline", "preprocessing", "data"):
            (folder / name).symlink_to(pipeline / name, target_is_directory=True)
        (folder / "run_pipeline.py").write_text(DRIVER, encoding="utf-8")
        (temp / "env" / "bin").mkdir(parents=True)
        (temp / "env" / "bin" / "python3").symlink_to(sys.executable)
        (temp / "no_analysis_package").mkdir()  # `import sbci` fails, whatever this Python has installed
        (temp / "no_analysis_package" / "sbci.py").write_text("raise ImportError('not in this test')\n", encoding="utf-8")
    return folder


def run_job(temp: Path, out: Path, workflow: dict[str, Any], *arguments: str, pipeline: Path = ROOT,
            fails_at: str = "", stale: bool = False, cancel: bool = False) -> dict[str, Any]:
    """workflow/run_subject.sbatch on a made-up subject, inside a pretended image: what it
    printed (times, the host and the temporary folder written as <...>), the calls it made of
    the driver since the folder was made, and the versions.json it wrote."""
    folder = job_folder(temp, pipeline)
    inp = temp / f"in_{len(list(temp.glob('in_*')))}"
    (inp / SUBJECT / "anat").mkdir(parents=True)
    (inp / "sbci_local.json").write_text(json.dumps(
        {"schema_version": "1.0", "mode": "preprocess", "approved": True, "workflow": workflow}), encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    environment = {
        "PATH": os.environ["PATH"], "HOME": str(temp), "SBCI_PIPELINE": str(folder), "SBCI_IMAGE": "pretended-image",
        "SBCI_ENV": str(temp / "env"), "SBCI_CORE_PY": str(temp / "env" / "bin" / "python3"),
        "SBCI_TEMPLATE_DIR": str(temp), "PYTHONPATH": str(temp / "no_analysis_package"),
        "PYTHONDONTWRITEBYTECODE": "1", "DRIVER_FAILS_AT": fails_at, "DRIVER_STALE": "1" if stale else "",
        "DRIVER_WAITS": "1" if cancel else "",
    }
    command = [shutil.which("bash"), str(folder / "workflow" / "run_subject.sbatch"), *arguments, str(inp), str(out)]
    if not cancel:
        done = subprocess.run(command, env=environment, capture_output=True, text=True)
    else:  # as Slurm cancels a job: SIGTERM to the job script alone, once a stage is under way
        job = subprocess.Popen(command, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 30
        while not (out / "driver_waiting").exists() and time.time() < deadline:
            time.sleep(0.05)
        job.send_signal(signal.SIGTERM)
        stdout, stderr = job.communicate(timeout=60)
        done = subprocess.CompletedProcess(command, job.returncode, stdout, stderr)

    def tidy(text: str) -> list[str]:
        text = text.replace(str(inp), "<IN>").replace(str(out), "<OUT>").replace(str(temp), "<TEMP>")
        text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:?\d\d", "<TIME>", text)
        text = re.sub(r"host=\S+", "host=<HOST>", text)
        text = re.sub(r"(?m)^\S+ +\d+ .* (\S+\.mat)$", r"<a listed file> \1", text)
        return text.splitlines()

    calls = out / "driver_calls.jsonl"
    versions = out / "config" / "versions.json"
    return {
        "exitCode": done.returncode, "printed": tidy(done.stdout), "errors": tidy(done.stderr),
        "driverCalls": [json.loads(line) for line in calls.read_text().splitlines()] if calls.is_file() else [],
        "versions": {key: value for key, value in json.loads(versions.read_text()).items()
                     if key not in ("pipeline", "pipeline_version")} if versions.is_file() else None,
        "sbciStageConfig": json.loads((out / "sbci_input" / "sbci_local.json").read_text())
        if (out / "sbci_input" / "sbci_local.json").is_file() else None,
    }


def job_script(root: Path, pipeline: Path = ROOT) -> dict[str, Any]:
    """An ordinary subject through the job script: the preflight, a whole run, the same run
    submitted again, and a run that stops at a stage and is then submitted again."""
    workflow = {"preprocessing_config": PROFILE, "stages": "all"}
    record = {"preflight": run_job(root, root / "out_preflight", workflow, "--inspect", pipeline=pipeline),
              "run": run_job(root, root / "out", workflow, pipeline=pipeline),
              "run again": run_job(root, root / "out", workflow, pipeline=pipeline),
              "stopped at fsfast": run_job(root, root / "out_stopped", workflow, pipeline=pipeline, fails_at="fsfast"),
              "after the stop": run_job(root, root / "out_stopped", workflow, pipeline=pipeline)}
    record["preprocess only"] = run_job(root, root / "out_preprocess", dict(workflow, stages="preprocess"), pipeline=pipeline)
    return record


@contextlib.contextmanager
def made_up_run():
    """A temporary folder with a licence file in it, and what the image provides to the stages
    (the template folder). Yields the folder and the settings of a run on route raw."""
    image_fixture.install()
    saved = os.environ.pop("FREESURFER_HOME", None)  # a FreeSurfer of this machine is no part of the record
    try:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            (root / "license.txt").write_text("made-up\n", encoding="ascii")
            yield root, {"preprocessing_config": PROFILE, "freesurfer_license": str(root / "license.txt")}
    finally:
        image_fixture.remove()
        if saved is not None:
            os.environ["FREESURFER_HOME"] = saved


def portable(record: Any, root: Path) -> Any:
    """`record` with every path of this machine written as <ROOT> or <PIPELINE> and a CPU count
    as <CPUS>; each stage then gets the fingerprint of its commands as they are written there."""
    text = json.dumps(record, sort_keys=True)
    text = text.replace(str(root), "<ROOT>").replace(str(ROOT), "<PIPELINE>")
    record = json.loads(re.sub(r"--nthr=\d+", "--nthr=<CPUS>", text))
    for run in record.values():
        stages = run.get("stages") if isinstance(run, dict) else None
        for stage, row in stages.items() if isinstance(stages, dict) else ():
            fingerprint = _action_fingerprint if stage == "prepare_data" else _stage_fingerprint
            row["actionFingerprint"] = fingerprint(row["commands"])
    return record


def snapshot() -> dict[str, Any]:
    """The whole record of an ordinary run."""
    with made_up_run() as (root, raw):
        return portable({
            "plans": plans(root / "plans"),
            "route raw": stage_runs(root / "raw", raw),
            "route corrected": stage_runs(root / "corrected", dict(raw, distortion_corrected_input=True)),
            "sbci": sbci_steps(root / "sbci"),
            "driver": driver_inspect(root / "driver", raw),
            "job script": job_script(root / "job"),
        }, root)


if __name__ == "__main__":
    json.dump(snapshot(), sys.stdout, indent=1, sort_keys=True)
    sys.stdout.write("\n")
