"""SC-only runs (workflow.sc_only): structural connectivity from a T1w and a DWI, with no fMRI.

The setting is asked for in sbci_local.json and never assumed from the data. Without it
nothing changes: the first test sets a whole ordinary run beside the record of the code as it
was before the setting existed (tests/ordinary_run_snapshot.py says how that record is made).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ordinary_run_snapshot as ordinary  # noqa: E402
from workflow import local_pipeline  # noqa: E402
from workflow.orchestration import build_orchestration_plan  # noqa: E402
from workflow.planner import (  # noqa: E402
    FMRI_STAGES, FSFAST_ENGINE_COMMANDS, SC_ONLY_NOTE, STAGE_COMMANDS, inventory_subject, plan_workflow,
)
from workflow.workflow_executor import profile_mismatches, sbci_stage_config, sc_only_run, stage_output_paths  # noqa: E402

BASELINE = Path(__file__).with_name("ordinary_run_baseline.json")
LINUX = sys.platform.startswith("linux") and bool(shutil.which("bash"))
SUBJECT = ordinary.SUBJECT
COMMANDS = ordinary.COMMANDS
ALL_STAGES = [*ordinary.PREPROCESSING, "sbci"]
SC_STAGES = tuple(stage for stage in ordinary.PREPROCESSING if stage not in FMRI_STAGES)
SC_PLAN = [*SC_STAGES, "sbci"]
SC_FILES = ["smoothed_sc_avg_0.005_ico4.mat", "sub_sc_avg_0.005_ico4.mat"]
# What a machine has that lacks every command only the fMRI stages use, FSFast's engines
# (Octave, MATLAB) among them.
FMRI_ONLY = ({name for stage in FMRI_STAGES for name in STAGE_COMMANDS[stage]} | set(FSFAST_ENGINE_COMMANDS.values())) - {
    name for stage, names in STAGE_COMMANDS.items() if stage not in FMRI_STAGES for name in names}
WITHOUT_FMRI_COMMANDS = {name: path for name, path in COMMANDS.items() if name not in FMRI_ONLY}


def differences(expected: Any, found: Any, where: str = "") -> list[str]:
    """Where two JSON values differ, one line per place."""
    if isinstance(expected, dict) and isinstance(found, dict):
        return [line for key in sorted(set(expected) | set(found))
                for line in (differences(expected[key], found[key], f"{where}/{key}") if key in expected and key in found
                             else [f"{where}/{key}: only in the {'baseline' if key in expected else 'run'}"])]
    if isinstance(expected, list) and isinstance(found, list) and len(expected) == len(found):
        return [line for index, pair in enumerate(zip(expected, found)) for line in differences(*pair, f"{where}[{index}]")]
    return [] if expected == found else [f"{where}: baseline {expected!r}, run {found!r}"]


REPLAN_LINE = "=== planning again with this job's settings <TIME> ==="


def without_replan(record: dict[str, Any]) -> dict[str, Any]:
    """The record without the one step jobs gained after the baseline was written: since
    20261204b a job in a used folder first plans again with its own settings, running nothing
    (one call in mode inspect, one line printed), so that a setting changed since the stages
    ran stops it (stale_stage) even when preprocessing had finished."""
    record = json.loads(json.dumps(record))
    for job in record.get("job script", {}).values():
        if REPLAN_LINE in job["printed"]:
            job["printed"].remove(REPLAN_LINE)
        job["driverCalls"] = [call for call in job["driverCalls"]
                              if (call["input"], call["output"], call["mode"]) != ("inspect_input", "OUT", "inspect")]
    return record


def stage_ids(plan: dict[str, Any]) -> list[str]:
    return [row["id"] for row in plan["stages"]]


def write_config(folder: Path, mode: str, workflow: dict[str, Any], **more: Any) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sbci_local.json").write_text(json.dumps(
        {"schema_version": "1.0", "mode": mode, "approved": mode != "inspect", "workflow": workflow, **more}), encoding="utf-8")


def run_driver(input_dir: Path, output_dir: Path, commands: dict[str, str] = COMMANDS) -> tuple[int, dict[str, Any]]:
    """run_pipeline.py's own code on a folder, with the commands of the image taken as found."""
    runtime = {"commands": commands, "synb0": {"status": "configured"}, "freesurferLicense": "found"}
    with mock.patch.object(local_pipeline, "probe_commands", return_value=runtime), \
            mock.patch.object(local_pipeline, "runtime_probe", return_value={"ready": True}), \
            contextlib.redirect_stdout(io.StringIO()):
        code = local_pipeline.main(["--input", str(input_dir), "--output", str(output_dir)])
    return code, json.loads((output_dir / "local_adapter_manifest.json").read_text(encoding="utf-8"))


def ready_subject(folder: Path) -> Path:
    """What the SC stages leave of a subject (registration, FreeSurfer, fODF), and no fMRI output."""
    subject = folder / SUBJECT
    for stage in ("t1_dwi_registration", "freesurfer", "fodf_tissue"):
        for path in stage_output_paths(stage, subject).values():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("made-up\n", encoding="ascii")
    return subject


@unittest.skipUnless(LINUX, "the pipeline and its job script run on Linux")
class OrdinaryRunUnchangedTests(unittest.TestCase):
    def test_a_run_without_the_setting_is_the_run_of_the_code_before_the_setting(self) -> None:
        """Plans, stage lists, commands, stage fingerprints, SBCI steps and the job script's
        calls and log, for a run that does not name workflow.sc_only: all as they were."""
        expected = json.loads(BASELINE.read_text(encoding="utf-8"))
        found = without_replan(ordinary.snapshot())
        self.assertEqual([], differences(expected, found)[:20])
        self.assertEqual(expected, found)

    def test_the_record_holds_a_whole_run(self) -> None:
        """The comparison above means little if the record were thin: it holds every stage
        of both routes with its commands, the plan before each, and the job script's runs."""
        record = json.loads(BASELINE.read_text(encoding="utf-8"))
        for route in ("route raw", "route corrected"):
            self.assertEqual(sorted(ordinary.PREPROCESSING), sorted(record[route]["stages"]))
            for stage in ordinary.PREPROCESSING:
                row = record[route]["stages"][stage]
                self.assertEqual("complete", row["state"])
                self.assertRegex(row["actionFingerprint"], "^[0-9a-f]{64}$")
                self.assertRegex(row["sourceFingerprint"], "^[0-9a-f]{64}$")
                self.assertTrue(row["markerFingerprintIsOfItsCommands"])
                self.assertEqual(ALL_STAGES, [name for name, _ in record[route]["plans"][f"before {stage}"]["stages"]])
        commands = {stage: len(row["commands"]) for stage, row in record["route raw"]["stages"].items()}
        self.assertEqual({"dwi_correction": 8, "fmri_correction": 6, "prepare_data": 5, "t1_dwi_registration": 1,
                          "freesurfer": 1, "fodf_tissue": 1, "fsfast": 1}, commands)
        self.assertEqual(ALL_STAGES, stage_ids(record["driver"]["plan"]))
        self.assertIn("step6_functional", [name for name, _, _ in record["sbci"]["all"]["started"]])
        self.assertEqual(8, len(record["job script"]["run"]["driverCalls"]))
        self.assertNotIn("sc_only", json.dumps(record["job script"]["run"]["versions"]))


class ScOnlyPlanTests(unittest.TestCase):
    def test_a_missing_bold_blocks_and_the_message_names_the_setting(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            inventory = inventory_subject(ordinary.raw_subject(Path(temp), bold=False))
            plan = plan_workflow(inventory, command_paths=COMMANDS, synb0_configured=True)
        self.assertFalse(plan["readyToRun"])
        self.assertEqual(ALL_STAGES, stage_ids(plan), "an absent BOLD alone never makes the plan an SC-only one")
        self.assertNotIn("scOnly", plan)
        self.assertEqual([{"stage": "input", "message": (
            "Missing resting-state BOLD scan. For structural connectivity alone, set workflow.sc_only to true "
            "in sbci_local.json: the run then needs no fMRI and produces no FC.")}], plan["blockers"])

    def test_the_setting_plans_the_sc_stages_alone_and_needs_no_bold_and_no_matlab(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            subject = ordinary.raw_subject(Path(temp), bold=False)
            plan = plan_workflow(inventory_subject(subject, sc_only=True), command_paths=WITHOUT_FMRI_COMMANDS,
                                 synb0_configured=True, sc_only=True)
            ordinary_plan = plan_workflow(inventory_subject(ordinary.raw_subject(Path(temp) / "with_bold")),
                                          command_paths=WITHOUT_FMRI_COMMANDS, synb0_configured=True)
        self.assertLessEqual({"octave-cli", "matlab"}, FMRI_ONLY)
        self.assertEqual(SC_PLAN, stage_ids(plan))
        self.assertEqual(([], True), (plan["blockers"], plan["readyToRun"]))
        self.assertEqual({"pending"}, {row["state"] for row in plan["stages"]})
        self.assertEqual((True, SC_ONLY_NOTE), (plan["scOnly"], plan["scOnlyNote"]))
        self.assertIn("no functional connectivity (FC) is produced", plan["scOnlyNote"])
        self.assertIn("SC only: no FC", plan["stages"][-1]["label"])
        # The same machine cannot run an ordinary subject: its fMRI stages lack their commands.
        self.assertEqual(["fmri_correction", "fsfast"], [row["stage"] for row in ordinary_plan["blockers"]])
        self.assertIn("octave-cli", ordinary_plan["blockers"][1]["message"])
        # Every other row of the SC-only plan is the ordinary plan's row for that stage.
        rows = {row["id"]: row for row in ordinary_plan["stages"]}
        self.assertEqual([rows[stage] for stage in SC_STAGES], plan["stages"][:-1])

    def test_the_setting_is_allowed_with_a_bold_and_ignores_what_only_fc_needs(self) -> None:
        """A BOLD without its JSON blocks an ordinary run; it is no part of an SC-only one."""
        with tempfile.TemporaryDirectory() as temp:
            subject = ordinary.raw_subject(Path(temp))
            (subject / "func" / f"{SUBJECT}_task-rest_bold.json").unlink()
            ordinary_plan = plan_workflow(inventory_subject(subject), command_paths=COMMANDS, synb0_configured=True)
            plan = plan_workflow(inventory_subject(subject, sc_only=True), command_paths=COMMANDS,
                                 synb0_configured=True, sc_only=True)
        self.assertEqual(["missing_bold_json"], [row.get("code") for row in ordinary_plan["blockers"]])
        self.assertEqual((SC_PLAN, [], True), (stage_ids(plan), plan["blockers"], plan["readyToRun"]))

    def test_the_setting_lifts_nothing_the_sc_stages_need(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            subject = ordinary.raw_subject(Path(temp), bold=False)
            (subject / "dwi" / f"{SUBJECT}_dwi.bval").write_text("0 1000\n", encoding="ascii")
            shutil.rmtree(subject / "anat")
            (subject / "func").mkdir()  # still a subject folder for the planner
            plan = plan_workflow(inventory_subject(subject, sc_only=True), command_paths={}, sc_only=True)
        messages = [row["message"] for row in plan["blockers"]]
        self.assertIn("Missing T1w anatomical scan.", messages)
        self.assertIn("gradient_count_mismatch", [row.get("code") for row in plan["blockers"]])
        self.assertTrue(any(message.startswith("Missing commands: ") for message in messages))
        self.assertTrue(any("Synb0-DISCO" in message for message in messages))
        self.assertFalse(any("BOLD" in message for message in messages))

    def test_finished_sc_alone_is_complete_for_an_sc_only_run_only(self) -> None:
        """A later ordinary run in the folder of an SC-only run must not take it for finished."""
        with tempfile.TemporaryDirectory() as temp:
            subject = ready_subject(Path(temp))
            connectome = subject / "dwi_pipeline" / "sbci_connectome"
            connectome.mkdir()
            (connectome / SC_FILES[0]).write_text("made-up\n", encoding="ascii")
            for sc_only in (False, True):
                inventory = inventory_subject(subject, sc_only=sc_only)
                plan = plan_workflow(inventory, command_paths=COMMANDS, sc_only=sc_only)
                self.assertEqual((sc_only, sc_only), (inventory["sbciReady"], inventory["completed"]["sbci"]))
                self.assertEqual(sc_only, all(row["state"] == "complete" for row in plan["stages"]))
                self.assertFalse(inventory["completedConnectivity"], "that route asks for an FC matrix")
            (connectome / "fc_avg_ico4.mat").write_text("made-up\n", encoding="ascii")
            self.assertEqual([True, True], [inventory_subject(subject, sc_only=value)["completed"]["sbci"] for value in (False, True)])

    def test_the_setting_must_be_true_or_false_and_cannot_ask_for_fc(self) -> None:
        self.assertEqual([False, False, True], [sc_only_run(value) for value in ({}, {"sc_only": False}, {"sc_only": True})])
        self.assertTrue(sc_only_run({"sc_only": True, "stages": "tractography"}))
        for workflow, text in (({"sc_only": "true"}, "must be true or false"), ({"sc_only": 1}, "must be true or false"),
                               ({"sc_only": True, "stages": "fc"}, "workflow.stages is fc")):
            with self.subTest(workflow=workflow):
                with self.assertRaisesRegex(RuntimeError, text):
                    sc_only_run(workflow)
                with self.assertRaisesRegex(RuntimeError, text):
                    sbci_stage_config({"workflow": workflow})
                with tempfile.TemporaryDirectory() as temp:
                    write_config(Path(temp), "inspect", workflow)
                    _, _, errors = local_pipeline.load_config(Path(temp))
                self.assertEqual(["invalid_sc_only"], [error["code"] for error in errors])

    def test_the_sbci_stage_is_told_and_runs_no_functional_step(self) -> None:
        self.assertEqual({"sc_only": True}, sbci_stage_config({"workflow": {"sc_only": True}})["workflow"])
        self.assertEqual({"stages": "tractography", "sc_only": True},
                         sbci_stage_config({"workflow": {"sc_only": True, "stages": "tractography"}})["workflow"])
        self.assertNotIn("workflow", sbci_stage_config({"workflow": {"sc_only": False}}))
        for stages, structural in (("all", True), ("tractography", True), ("preprocess", False), ("fc", False)):
            self.assertEqual((structural, False), local_pipeline.requested_sbci_steps({"stages": stages, "sc_only": True}))
        self.assertEqual((True, True), local_pipeline.requested_sbci_steps({"sc_only": "true"}), "only true switches it on")

    def test_a_route_can_disagree_about_the_dwi_only(self) -> None:
        """An SC-only run has no BOLD to correct: a profile written for corrected DWI and raw
        BOLD fits corrected DWI, and raw DWI still does not fit it."""
        profile = "datasets/hcp-ya/profile.conf"  # INPUT_ROUTE=corrected_dwi_raw_bold
        plan = {"stages": [{"id": "dwi_correction", "state": "pending"}]}
        corrected = {"preprocessing_config": profile, "distortion_corrected_input": True}
        self.assertEqual([], profile_mismatches(dict(corrected, sc_only=True), {}, plan))
        self.assertEqual(1, len(profile_mismatches(corrected, {}, plan)), "without the setting it is as it was")
        raw = profile_mismatches({"preprocessing_config": profile, "sc_only": True}, {}, plan)
        self.assertEqual(1, len(raw))
        self.assertIn("INPUT_ROUTE=corrected_dwi_raw_bold", raw[0])

    def test_the_written_plan_asks_for_no_functional_artifact(self) -> None:
        stages = [{"id": "sbci", "state": "pending"}]
        self.assertEqual(["structuralConnectome", "functionalConnectome"],
                         build_orchestration_plan(None, {}, {"stages": stages}, {})["requiredArtifactRoles"])
        self.assertEqual(["structuralConnectome"],
                         build_orchestration_plan(None, {}, {"stages": stages, "scOnly": True}, {})["requiredArtifactRoles"])


@unittest.skipUnless(os.name == "posix", "the pipeline runs on Linux")
class ScOnlyStageTests(unittest.TestCase):
    def test_every_stage_of_an_sc_only_run_is_that_stage_of_an_ordinary_run(self) -> None:
        """Same commands, working folder, settings and fingerprint as in the record of an
        ordinary run, with or without a BOLD in the input. So its results are those of an
        ordinary run of the subject, and an ordinary run in the same folder takes them over."""
        baseline = json.loads(BASELINE.read_text(encoding="utf-8"))["route raw"]["stages"]
        for bold in (False, True):
            with self.subTest(bold=bold), ordinary.made_up_run() as (root, raw):
                run = ordinary.portable({"run": ordinary.stage_runs(
                    root / "raw", dict(raw, sc_only=True), stages=SC_STAGES, bold=bold)}, root)["run"]
                self.assertEqual(sorted(SC_STAGES), sorted(run["stages"]))
                for position, stage in enumerate(SC_STAGES):
                    for key in ("state", "commands", "started", "actionFingerprint", "distortionCorrectedInput"):
                        self.assertEqual(baseline[stage][key], run["stages"][stage][key], (stage, key))
                    # A BOLD in the input is copied with the subject, so the source is then the same too.
                    self.assertEqual(bold, baseline[stage]["sourceFingerprint"] == run["stages"][stage]["sourceFingerprint"])
                    before = run["plans"][f"before {stage}"]
                    self.assertEqual([[name, "complete" if index < position else "pending"] for index, name in enumerate(SC_PLAN)],
                                     before["stages"])
                    self.assertEqual(([], True), (before["blockers"], before["readyToRun"]))
                self.assertEqual([[name, "pending" if name == "sbci" else "complete"] for name in SC_PLAN],
                                 run["plans"][f"after {SC_STAGES[-1]}"]["stages"])
                ready = run["inventoryAfterPreprocessing"]
                self.assertEqual((True, False, False), (ready["sbciReady"], ready["completed"]["fsfast"], ready["completed"]["sbci"]))

    def test_an_ordinary_run_takes_over_the_stages_of_an_sc_only_run(self) -> None:
        """After an SC-only run in the folder, an ordinary run finds the SC stages complete and
        the two fMRI stages to do: it does not start over and does not skip to SBCI."""
        with ordinary.made_up_run() as (root, raw):
            ordinary.stage_runs(root, dict(raw, sc_only=True), stages=SC_STAGES)
            work_subject = root / "out" / "files" / "preprocessing_work" / SUBJECT
            plan = plan_workflow(inventory_subject(work_subject), command_paths=COMMANDS, synb0_configured=True)
            self.assertEqual([[name, "pending" if name in (*FMRI_STAGES, "sbci") else "complete"] for name in ALL_STAGES],
                             ordinary.plan_summary(plan)["stages"])
            self.assertEqual(([], True), (plan["blockers"], plan["readyToRun"]))
            # The stage it did, asked for again without the setting: found complete, not run again.
            runner = ordinary.StageRunner("freesurfer", work_subject)
            again = local_pipeline.execute_workflow_stage_safely(
                "freesurfer", root / "in" / SUBJECT, root / "out", COMMANDS, raw, runner=runner, parameters={})
            self.assertEqual(("skipped_complete", []), (again["state"], runner.calls))

    def test_a_job_started_without_a_preflight_is_told_of_the_setting_at_the_bold_stage(self) -> None:
        """Without the setting such a job still stops at the first fMRI stage for want of a
        BOLD, as it did; the message now names the setting, as the preflight's does."""
        with ordinary.made_up_run() as (root, raw):
            subject = ordinary.raw_subject(root / "in", bold=False)
            stopped = local_pipeline.execute_workflow_stage_safely("fmri_correction", subject, root / "out", COMMANDS, raw)
        self.assertEqual("blocked", stopped["state"])
        self.assertIn("requires a non-empty resting-state BOLD", stopped["message"])
        self.assertIn("set workflow.sc_only to true in sbci_local.json", stopped["message"])


@unittest.skipUnless(os.name == "posix", "the pipeline runs on Linux")
class ScOnlyDriverTests(unittest.TestCase):
    def test_the_preflight_plan_of_a_subject_without_bold(self) -> None:
        with ordinary.made_up_run() as (root, raw):
            ordinary.raw_subject(root / "in", bold=False)
            write_config(root / "in", "inspect", raw)
            _, blocked = run_driver(root / "in", root / "blocked", WITHOUT_FMRI_COMMANDS)
            write_config(root / "in", "inspect", dict(raw, sc_only=True))
            code, manifest = run_driver(root / "in", root / "sc_only", WITHOUT_FMRI_COMMANDS)
            # Not true, so not on: the run is planned as an ordinary one, and the value is refused.
            write_config(root / "in", "inspect", dict(raw, sc_only="true"))
            _, refused = run_driver(root / "in", root / "refused", WITHOUT_FMRI_COMMANDS)
        plan = blocked["workflow"]["plan"]
        self.assertEqual((ALL_STAGES, False), (stage_ids(plan), plan["readyToRun"]))
        self.assertIn("set workflow.sc_only to true in sbci_local.json", " ".join(row["message"] for row in plan["blockers"]))
        plan = manifest["workflow"]["plan"]
        self.assertEqual((0, "completed_local_workflow_plan", []), (code, manifest["status"], manifest["issues"]))
        self.assertEqual((SC_PLAN, [], True, True), (stage_ids(plan), plan["blockers"], plan["readyToRun"], plan["scOnly"]))
        self.assertEqual("dwi_correction", manifest["workflow"]["executor"]["nextStage"]["id"])
        self.assertEqual(ALL_STAGES, stage_ids(refused["workflow"]["plan"]))
        self.assertEqual(["invalid_sc_only"], [row["code"] for row in refused["issues"]])
        self.assertEqual("documented_blocked_local_preflight", refused["status"])

    def test_the_sbci_stage_runs_without_fsfast_output_and_reports_sc_alone(self) -> None:
        """The job script's SBCI call (mode preprocess with the stage's own settings) and mode
        production: steps 2 to 5 only, no fMRI asked of the subject, and a finished run."""
        parsed = mock.Mock(returncode=0, stderr="", stdout=json.dumps(
            {key: {"valid": True} for key in ("structuralMat", "structuralSparse", "subcorticalStructural")}))

        def execute(pipeline_root, subject, output_dir, parameters, runtime_python, functional=True, structural=True):
            connectome = output_dir / "files" / "work" / subject.name / "dwi_pipeline" / "sbci_connectome"
            connectome.mkdir(parents=True)
            for name in (*SC_FILES, "smoothed_sc_avg_0.005_ico4.npz"):
                (connectome / name).write_text("made-up\n", encoding="ascii")
            return [{"name": "step5_structural", "exitCode": 0, "elapsedSeconds": 0.0, "log": ""}], connectome

        for mode in ("preprocess", "production"):
            with self.subTest(mode=mode), ordinary.made_up_run() as (root, raw):
                ready_subject(root / "in")
                stage_config = sbci_stage_config({"workflow": dict(raw, sc_only=True)})
                write_config(root / "in", mode, stage_config["workflow"], parameters=stage_config["parameters"])
                with mock.patch.object(local_pipeline, "execute_local", side_effect=execute) as executed, \
                        mock.patch.object(local_pipeline, "run_subject_metadata_probe", return_value={"ready": True}), \
                        mock.patch.object(local_pipeline.subprocess, "run", return_value=parsed):
                    code, manifest = run_driver(root / "in", root / "out")
                self.assertEqual((0, "completed_official_runtime", True, []),
                                 (code, manifest["status"], manifest["completed"], manifest["issues"]))
                self.assertFalse(executed.call_args.kwargs["functional"])
                self.assertTrue(executed.call_args.kwargs.get("structural", True))
                validation = manifest["validation"] if mode == "production" else manifest["preprocessing"]["validation"]
                self.assertEqual(["structuralMat", "structuralSparse", "subcorticalStructural"], sorted(validation["expected"]))
                self.assertTrue(validation["ready"])
                self.assertIn("Required SC artifacts have validated", validation["message"])
                self.assertIn("no functional connectivity (FC) is produced", validation["message"])
                self.assertNotIn("SC and FC", json.dumps(manifest))
                plan = manifest["workflow"]["plan"]
                self.assertEqual((SC_PLAN, True), (stage_ids(plan), plan["scOnly"]))
                # The same subject without the setting is not ready for SBCI: no FSFast output.
                write_config(root / "in", "inspect", {})
                with mock.patch.object(local_pipeline, "execute_local") as executed:
                    _, manifest = run_driver(root / "in", root / "ordinary")
                executed.assert_not_called()
                self.assertFalse(manifest["workflow"]["inventory"]["sbciReady"])
                states = {row["id"]: row["state"] for row in manifest["workflow"]["plan"]["stages"]}
                self.assertEqual(("complete", "pending", "pending"), (states["fodf_tissue"], states["fsfast"], states["sbci"]))

    def test_what_the_sbci_stage_asks_of_the_subject_and_of_its_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            subject = ready_subject(Path(temp))
            self.assertEqual([], local_pipeline.inspect_subject(subject, functional=False))
            self.assertEqual(["missing_fmri_runs"], [row["code"] for row in local_pipeline.inspect_subject(subject)])
            wanted = local_pipeline.validate_connectivity(Path(temp), local_pipeline.DEFAULT_PARAMETERS,
                                                          Path(sys.executable), sc_only=True)
        self.assertEqual(["structuralMat", "structuralSparse", "subcorticalStructural"], sorted(wanted["expected"]))
        self.assertFalse(wanted["ready"])

    def test_the_sbci_work_tree_of_a_subject_without_fmri_has_no_link_to_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            subject = ready_subject(Path(temp) / "in")
            local_pipeline.prepare_work_tree(subject, Path(temp) / "sc_only" / SUBJECT)
            self.assertFalse(os.path.lexists(Path(temp) / "sc_only" / SUBJECT / "fmri"))
            self.assertTrue((Path(temp) / "sc_only" / SUBJECT / "dwi_pipeline" / "diffusion").is_symlink())
            (subject / "fmri" / "bold" / "001").mkdir(parents=True)  # with fMRI output: linked, as always
            local_pipeline.prepare_work_tree(subject, Path(temp) / "ordinary" / SUBJECT)
            self.assertTrue((Path(temp) / "ordinary" / SUBJECT / "fmri").is_symlink())


@unittest.skipUnless(LINUX, "the job script runs on Linux")
class ScOnlyJobScriptTests(unittest.TestCase):
    """workflow/run_subject.sbatch as it runs inside the image, with the stand-in driver of
    tests/ordinary_run_snapshot.py (one stage per call, nothing computed)."""

    SETTINGS = {"preprocessing_config": ordinary.PROFILE, "sc_only": True}
    ORDINARY = {"preprocessing_config": ordinary.PROFILE}

    def results(self, out: Path) -> list[str]:
        return sorted(path.name for path in (out / "sbci_output" / "files" / "work" / SUBJECT / "dwi_pipeline" / "sbci_connectome").iterdir())

    def assert_no_stage_was_misplaced(self, out: Path) -> None:
        self.assertFalse((out / "SBCI_STARTED_BY_A_PREPROCESSING_CALL").exists())

    def test_the_preflight_says_that_the_run_is_sc_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            done = ordinary.run_job(Path(temp), Path(temp) / "out", self.SETTINGS, "--inspect")
        self.assertEqual((0, []), (done["exitCode"], done["errors"]))
        self.assertEqual("status completed_local_workflow_plan readyToRun True", done["printed"][0])
        self.assertEqual("  SC-only run (stand-in driver).", done["printed"][1])
        self.assertEqual(SC_PLAN, [line.split()[0] for line in done["printed"][2:]])
        self.assertEqual([{"input": "inspect_input", "output": "inspect", "mode": "inspect", "stages": "all", "sc_only": True}],
                         done["driverCalls"])

    def test_an_sc_only_run_reads_as_finished_and_an_ordinary_run_then_adds_fc(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root, out = Path(temp), Path(temp) / "out"
            done = ordinary.run_job(root, out, self.SETTINGS)
            self.assertEqual((0, []), (done["exitCode"], done["errors"]))
            printed = done["printed"]
            self.assertRegex(printed[0], r" stages=all sc_only=true started=<TIME>$")
            self.assertEqual([f"completed_preprocessing_stage {stage} complete {following} sc_only"
                              for stage, following in zip(SC_STAGES, SC_PLAN[1:])],
                             [line for line in printed if line.startswith("completed_preprocessing_stage")])
            self.assertEqual("completed_official_runtime sbci complete sbci sc_only", printed[printed.index("=== SBCI <TIME> ===") + 1])
            self.assertEqual([f"<a listed file> {name}" for name in SC_FILES], [line for line in printed if line.endswith(".mat")])
            self.assertIn("SC-only run (workflow.sc_only): the structural connectivity above is the whole result; "
                          "no FC was asked for and none was produced.", printed)
            self.assertEqual("finished=<TIME> rc=0", printed[-1])
            self.assertNotIn("STOPPED", " ".join(printed + done["errors"]))
            # One call per SC stage, then SBCI's own; each was told that the run is SC-only.
            self.assertEqual([("IN", "OUT")] * len(SC_STAGES) + [("sbci_input", "sbci_output")],
                             [(call["input"], call["output"]) for call in done["driverCalls"]])
            self.assertEqual({True}, {call["sc_only"] for call in done["driverCalls"]})
            self.assertEqual({"sc_only": True}, done["sbciStageConfig"]["workflow"])
            self.assertEqual((True, False), (done["versions"]["sc_only"], done["versions"]["functional_connectivity"]))
            self.assertEqual(SC_FILES, self.results(out))
            self.assert_no_stage_was_misplaced(out)

            # The same folder, without the setting: the plan is made again, the two fMRI stages
            # run, and SBCI runs with FC. Nothing of the SC-only run is taken for FC.
            again = ordinary.run_job(root, out, self.ORDINARY)
            self.assertEqual((0, []), (again["exitCode"], again["errors"]))
            calls = again["driverCalls"][len(done["driverCalls"]):]
            self.assertEqual([("inspect_input", "OUT", "inspect"), ("IN", "OUT", "preprocess"), ("IN", "OUT", "preprocess"),
                              ("sbci_input", "sbci_output", "preprocess")],
                             [(call["input"], call["output"], call["mode"]) for call in calls])
            self.assertEqual({False}, {call["sc_only"] for call in calls})
            self.assertIn(REPLAN_LINE, again["printed"])
            self.assertEqual(["completed_preprocessing_stage fmri_correction complete fsfast",
                              "completed_preprocessing_stage fsfast complete sbci"],
                             [line for line in again["printed"] if line.startswith("completed_preprocessing_stage")])
            self.assertNotIn("sc_only", json.dumps([again["versions"], again["sbciStageConfig"], again["printed"][0]]))
            self.assertEqual(sorted([*SC_FILES, "fc_avg_ico4.mat"]), self.results(out))
            self.assert_no_stage_was_misplaced(out)

    def test_an_ordinary_run_that_stopped_at_fsfast_goes_on_as_an_sc_only_run(self) -> None:
        """Without MATLAB an ordinary run stops at FSFast. With the setting added, the same
        folder goes straight on to SBCI: no stage is repeated, and none is called out of place."""
        with tempfile.TemporaryDirectory() as temp:
            root, out = Path(temp), Path(temp) / "out"
            stopped = ordinary.run_job(root, out, self.ORDINARY, fails_at="fsfast")
            self.assertEqual(1, stopped["exitCode"])
            done = ordinary.run_job(root, out, self.SETTINGS)
            self.assertEqual((0, []), (done["exitCode"], done["errors"]))
            calls = done["driverCalls"][len(stopped["driverCalls"]):]
            self.assertEqual([("inspect_input", "OUT", "inspect", True), ("sbci_input", "sbci_output", "preprocess", True)],
                             [(call["input"], call["output"], call["mode"], call["sc_only"]) for call in calls])
            self.assertNotIn("=== preprocessing call", " ".join(done["printed"]))
            self.assertEqual("finished=<TIME> rc=0", done["printed"][-1])
            self.assertEqual(SC_FILES, self.results(out))
            self.assertTrue(done["versions"]["sc_only"])
            self.assert_no_stage_was_misplaced(out)

    def test_a_stopped_sbci_stage_is_not_called_a_whole_result(self) -> None:
        """The driver ends with exit 0 when its checks of the subject stop the SBCI stage, for
        any run. The line that calls an SC-only result whole is printed for a completed stage only."""
        with tempfile.TemporaryDirectory() as temp:
            done = ordinary.run_job(Path(temp), Path(temp) / "out", self.SETTINGS, fails_at="sbci")
        self.assertIn("documented_blocked_local_preflight None None sbci sc_only", done["printed"])
        self.assertNotIn("the whole result", " ".join(done["printed"]))

    def test_preprocessing_alone_and_a_contradiction(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            done = ordinary.run_job(root, root / "out", dict(self.SETTINGS, stages="preprocess"))
            self.assertEqual((0, len(SC_STAGES)), (done["exitCode"], len(done["driverCalls"])))
            self.assertRegex(done["printed"][-1], r"^preprocessing complete; SBCI not requested .* rc=0$")
            for workflow, text in ((dict(self.SETTINGS, stages="fc"), "ERROR: workflow.sc_only is true, so this run produces no FC"),
                                   (dict(self.SETTINGS, sc_only="yes"), "ERROR: workflow.sc_only must be true or false.")):
                for arguments in ((), ("--inspect",)):
                    out = root / f"out_{len(list(root.glob('out_*')))}"
                    refused = ordinary.run_job(root, out, workflow, *arguments)
                    self.assertEqual((2, [], []), (refused["exitCode"], refused["driverCalls"], refused["printed"]))
                    self.assertIn(text, refused["errors"][0])

    def test_no_matlab_is_looked_for_bound_or_missed(self) -> None:
        """Outside the image: the job of an SC-only run binds no MATLAB and prints no warning
        about one, whether this machine has a MATLAB or not. An ordinary job binds one it finds;
        only one whose profile sets FSFAST_ENGINE=matlab warns when there is none."""
        with tempfile.TemporaryDirectory() as name:
            temp = Path(name).resolve()
            apptainer, matlab = temp / "bin" / "apptainer", temp / "MATLAB" / "bin" / "matlab"
            for tool, text in ((apptainer, 'printf "%s\\n" "$@"'), (matlab, "")):
                tool.parent.mkdir(parents=True)
                tool.write_text("#!/bin/sh\n" + text + "\n", encoding="utf-8")
                tool.chmod(0o755)
            (temp / "sbci-full.sif").write_text("x", encoding="utf-8")
            (temp / "in" / SUBJECT).mkdir(parents=True)
            (temp / "out").mkdir()
            base = {k: v for k, v in os.environ.items() if k not in ("SBCI_IMAGE", "SBCI_PIPELINE", "SBCI_IMAGE_ENV", "SBCI_NO_MATLAB")}
            base["SBCI_FULL_IMAGE"] = str(temp / "sbci-full.sif")

            def job(workflow: dict[str, Any], with_matlab: bool, **environment: str) -> subprocess.CompletedProcess:
                (temp / "in" / "sbci_local.json").write_text(json.dumps({"workflow": workflow}, indent=2), encoding="utf-8")
                path = f"{apptainer.parent}:{matlab.parent}:{base['PATH']}" if with_matlab else f"{apptainer.parent}:{base['PATH']}"
                done = subprocess.run([shutil.which("bash"), (ROOT / "workflow" / "run_subject.sbatch").as_posix(), "--inspect",
                                       str(temp / "in"), str(temp / "out")],
                                      env={**base, **environment, "PATH": path}, capture_output=True, text=True)
                self.assertEqual(0, done.returncode, done.stderr)
                return done

            for with_matlab in (True, False):
                done = job({"sc_only": True}, with_matlab)
                self.assertEqual("", done.stderr)
                self.assertNotIn("MATLAB", done.stdout)
                self.assertNotIn("PREPEND_PATH", done.stdout)
                self.assertNotIn(str(matlab.parent.parent), done.stdout)
            bound = job({"sc_only": False}, True, SBCI_NO_MATLAB="1")  # the environment cannot switch it on
            self.assertIn(f"PREPEND_PATH={matlab.parent}", bound.stdout.splitlines())
            if not shutil.which("matlab"):
                self.assertNotIn("matlab", job({}, False).stderr.lower())
                self.assertNotIn("matlab", job({"preprocessing_config": "datasets/abcd/profile.conf"}, False).stderr.lower())
                historical = job({"preprocessing_config": "datasets/abcd/profile.historical.conf"}, False)
                self.assertIn("WARNING: the profile sets FSFAST_ENGINE=matlab, but no matlab is on PATH", historical.stderr)
                sc_only = job({"sc_only": True, "preprocessing_config": "datasets/abcd/profile.historical.conf"}, False)
                self.assertEqual("", sc_only.stderr)

            # A MATLAB that is found: a warning when it is not R2018b, for a profile that uses it.
            release = f"WARNING: the MATLAB at {matlab.parent.parent} is not R2018b"
            historical, octave = ({"preprocessing_config": f"datasets/abcd/{name}"} for name in ("profile.historical.conf", "profile.conf"))
            self.assertIn(release, job(historical, True).stderr)  # no VersionInfo.xml
            for text, warned in (("R2026a", True), ("R2018b", False)):
                (matlab.parent.parent / "VersionInfo.xml").write_text(
                    f"<?xml version=\"1.0\"?>\n<MathWorks_version_info>\n<release>{text}</release>\n</MathWorks_version_info>\n", encoding="utf-8")
                self.assertEqual(warned, release in job(historical, True).stderr, text)
                self.assertNotIn(release, job(octave, True).stderr)
            (matlab.parent.parent / "VersionInfo.xml").write_text("<release>R2026a</release>\n", encoding="utf-8")
            self.assertEqual("", job({"sc_only": True, **historical}, True).stderr)


class ScOnlyDocumentTests(unittest.TestCase):
    def test_the_setting_is_in_the_contract_and_the_dataset_guide(self) -> None:
        schema = json.loads((ROOT / "workflow" / "contracts" / "sbci.local.schema.json").read_text(encoding="utf-8"))
        setting = schema["properties"]["workflow"]["properties"]["sc_only"]
        self.assertEqual(("boolean", False), (setting["type"], setting["default"]))
        self.assertIn("never switched on by the data", setting["description"])
        guide = (ROOT / "datasets" / "README.md").read_text(encoding="utf-8")
        self.assertIn('"sc_only": true', guide)
        self.assertIn("functional_connectivity", guide)


if __name__ == "__main__":
    unittest.main()
