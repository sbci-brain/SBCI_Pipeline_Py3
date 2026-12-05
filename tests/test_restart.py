"""workflow.restart_from: what it sets aside, what it refuses, and how the driver and the job
script use it (workflow/restart.py)."""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ordinary_run_snapshot as ordinary  # noqa: E402
from workflow import local_pipeline  # noqa: E402
from workflow.planner import STAGE_ORDER  # noqa: E402
from workflow.preprocessing_executor import work_tree_record, write_json_atomic  # noqa: E402
from workflow.restart import describe_restart, perform_restart, plan_restart  # noqa: E402
from workflow.workflow_executor import stage_settings  # noqa: E402

LINUX = sys.platform.startswith("linux") and bool(shutil.which("bash"))
NAME = "sub-001"


def finish(state: Path, stage: str, work: Path, **more: object) -> None:
    """A stage's marker as the executors write it: with the work tree as the stage left it."""
    write_json_atomic(state / f"{stage}.json", {"stage": stage, "state": "complete", "workTree": work_tree_record(work), **more})


def three_stages(out: Path, settings: dict[str, dict[str, object]] | None = None) -> tuple[Path, Path]:
    """prepare_data, registration (which moves prepare's flip_x.bval, as preproc_step2 does) and
    fODF finished; fsfast failed part-way; SBCI results where the job script puts them."""
    settings = settings or {}
    work = out / "files" / "preprocessing_work" / NAME
    state = out / "files" / "preprocessing_work" / "state"
    (work / "dwi").mkdir(parents=True)
    (work / "dwi" / "dwi.nii.gz").write_text("input")
    pipeline = work / "dwi_pipeline"
    pipeline.mkdir()
    (pipeline / "flip_x.bval").write_text("0 1000")
    (pipeline / "data.nii.gz").write_text("data")
    finish(state, "prepare_data", work)
    (pipeline / "diffusion" / "dti").mkdir(parents=True)
    (pipeline / "flip_x.bval").rename(pipeline / "diffusion" / "flip_x.bval")
    (pipeline / "diffusion" / "dti" / "fa.nii.gz").write_text("fa")
    (pipeline / "structure").mkdir()
    (pipeline / "structure" / "t1_warped.nii.gz").write_text("t1")
    finish(state, "t1_dwi_registration", work, settings=settings.get("t1_dwi_registration", {}))
    (pipeline / "diffusion" / "fodf").mkdir()
    (pipeline / "diffusion" / "fodf" / "fodf.nii.gz").write_text("fodf")
    (pipeline / "structure" / "map_wm.nii.gz").write_text("wm")
    finish(state, "fodf_tissue", work, settings=settings.get("fodf_tissue", {}))
    (work / "fsfast").mkdir()
    (work / "fsfast" / "partial.nii.gz").write_text("partial")
    (out / "sbci_output" / "files").mkdir(parents=True)
    (out / "derivatives").mkdir()
    return work, state


class RestartPlanTests(unittest.TestCase):
    def test_restart_from_the_stale_stage_sets_aside_it_and_what_came_after(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            work, state = three_stages(out)
            plan = plan_restart("fodf_tissue", ["fodf_tissue"], out, NAME)
            self.assertIsNone(plan["problem"])
            self.assertEqual(["fodf_tissue"], plan["stages"])
            self.assertEqual(["dwi_pipeline/diffusion/fodf", "dwi_pipeline/structure/map_wm.nii.gz", "fsfast"], plan["setAside"])
            self.assertEqual([], plan["moveBack"])
            self.assertEqual(["sbci_output", "derivatives"], plan["sbciResults"])
            folder = perform_restart(plan, out, NAME)
            self.assertFalse((work / "dwi_pipeline" / "diffusion" / "fodf").exists())
            self.assertFalse((work / "fsfast").exists())
            self.assertEqual("fodf", (folder / "work" / NAME / "dwi_pipeline" / "diffusion" / "fodf" / "fodf.nii.gz").read_text())
            self.assertEqual("fa", (work / "dwi_pipeline" / "diffusion" / "dti" / "fa.nii.gz").read_text())
            self.assertEqual(["prepare_data.json", "t1_dwi_registration.json"], sorted(path.name for path in state.iterdir()))
            self.assertTrue((folder / "state" / "fodf_tissue.json").is_file())
            self.assertTrue((folder / "sbci_output").is_dir() and not (out / "sbci_output").exists())
            self.assertEqual("done", json.loads((folder / "restart.json").read_text())["state"])
            # Nothing is stale any more, so a run that goes on with the setting still there does nothing.
            self.assertEqual([], plan_restart("fodf_tissue", [], out, NAME)["stages"])

    def test_a_file_a_later_stage_moved_is_moved_back(self) -> None:
        """Registration moves prepare_data's flip_x.bval into diffusion/; restarting from
        registration keeps prepare_data, so the file goes back where prepare_data left it."""
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            work, state = three_stages(out)
            plan = plan_restart("t1_dwi_registration", ["fodf_tissue"], out, NAME)
            self.assertIsNone(plan["problem"])
            self.assertEqual(["t1_dwi_registration", "fodf_tissue"], plan["stages"])
            self.assertEqual([["dwi_pipeline/diffusion/flip_x.bval", "dwi_pipeline/flip_x.bval"]], plan["moveBack"])
            self.assertEqual(["dwi_pipeline/diffusion", "dwi_pipeline/structure", "fsfast"], plan["setAside"])
            perform_restart(plan, out, NAME)
            self.assertEqual("0 1000", (work / "dwi_pipeline" / "flip_x.bval").read_text())
            self.assertEqual(["data.nii.gz", "flip_x.bval"], sorted(path.name for path in (work / "dwi_pipeline").iterdir()))
            self.assertEqual(["prepare_data.json"], [path.name for path in state.iterdir()])

    def test_what_cannot_be_set_aside_one_stage_at_a_time_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            work, state = three_stages(out)
            # Not later than the earliest stale stage.
            problem = plan_restart("fodf_tissue", ["fodf_tissue", "t1_dwi_registration"], out, NAME)["problem"]
            self.assertIn("t1_dwi_registration comes before it", problem)
            # A file the kept stage left, changed afterwards, cannot be restored.
            with (work / "dwi_pipeline" / "data.nii.gz").open("a") as stream:
                stream.write(" changed")
            problem = plan_restart("fodf_tissue", ["fodf_tissue"], out, NAME)["problem"]
            self.assertIn("After t1_dwi_registration finished, a later stage changed or removed files it left "
                          "(dwi_pipeline/data.nii.gz)", problem)
            self.assertIn("restart from t1_dwi_registration or an earlier stage", problem)
            # A marker without the record (a release before 20261204b).
            record = json.loads((state / "t1_dwi_registration.json").read_text())
            del record["workTree"]
            (state / "t1_dwi_registration.json").write_text(json.dumps(record))
            self.assertIn("t1_dwi_registration finished without a record",
                          plan_restart("fodf_tissue", ["fodf_tissue"], out, NAME)["problem"])
            # From the first stage that ran, the whole work tree goes, record or not.
            plan = plan_restart("prepare_data", ["fodf_tissue"], out, NAME)
            self.assertIsNone(plan["problem"])
            self.assertTrue(plan["retireWorkTree"])
            folder = perform_restart(plan, out, NAME)
            self.assertFalse(work.exists())
            self.assertTrue((folder / "work" / NAME / "dwi" / "dwi.nii.gz").is_file())
            self.assertEqual([], list(state.iterdir()))


    def test_the_restart_line_counts_what_it_sets_aside(self) -> None:
        plan = {"from": "psc", "stages": ["psc"], "sbciResults": []}
        self.assertTrue(describe_restart(plan).endswith("set aside psc in files/restart-<time>/ and run it again."))
        self.assertTrue(describe_restart(plan, Path("r")).endswith("; it runs again with the current settings."))
        plan["sbciResults"] = ["sbci_output"]
        self.assertTrue(describe_restart(plan).endswith("and run them again."))


class RestartDriverTests(unittest.TestCase):
    """local_pipeline.main with a planner that reads the markers: a stage is finished when its
    marker is there. The preflight shows the restart; an approved preprocess call carries it out."""

    def run_main(self, input_dir: Path, out: Path, workflow: dict, mode: str, *more: str) -> dict:
        planned = Path(more[more.index("--state-from") + 1]) if "--state-from" in more else out
        state = planned / "files" / "preprocessing_work" / "state"
        stages = ("prepare_data", "t1_dwi_registration", "fodf_tissue", "fsfast", "sbci")

        def inventory(subject: Path, sc_only: bool = False) -> dict:
            return {"raw": {"t1": "t1", "dwi": "dwi", "bold": None}, "sbciReady": False, "pscReady": False,
                    "rawMetadata": {}, "completed": {stage: (state / f"{stage}.json").is_file() for stage in STAGE_ORDER}}

        def plan(inventory: dict, **_: object) -> dict:
            return {"readyToRun": True, "blockers": [], "stages": [
                {"id": stage, "state": "complete" if inventory["completed"][stage] else "pending", "missingCommands": []}
                for stage in stages]}

        (input_dir / "sbci_local.json").write_text(json.dumps(
            {"schema_version": "1.0", "mode": mode, "approved": mode == "preprocess", "workflow": workflow}))
        with (
            mock.patch.object(local_pipeline, "inventory_subject", side_effect=inventory),
            mock.patch.object(local_pipeline, "plan_workflow", side_effect=plan),
            mock.patch.object(local_pipeline, "probe_commands", return_value={"commands": {}}),
            mock.patch.object(local_pipeline, "runtime_probe", return_value={"ready": True}),
            mock.patch.object(local_pipeline, "execute_workflow_stage_safely",
                              return_value={"stage": "fodf_tissue", "state": "complete"}) as execute,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            local_pipeline.main(["--input", str(input_dir), "--output", str(out), *more])
        manifest = json.loads((out / "local_adapter_manifest.json").read_text())
        manifest["executed"] = [call.args[0] for call in execute.call_args_list]
        return manifest

    def test_preview_then_restart_then_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "in" / NAME / "dwi_pipeline").mkdir(parents=True)
            profile = root / "profile.conf"
            profile.write_text("SHELL_POLICY=nearest_1000\nSH_ORDER=6\n")
            workflow = {"preprocessing_config": str(profile)}
            out = root / "out"
            three_stages(out, {stage: stage_settings(stage, workflow, {}) for stage in ("t1_dwi_registration", "fodf_tissue")})
            profile.write_text("SHELL_POLICY=nearest_1000\nSH_ORDER=8\n")

            # The changed setting stops the run, and the message names restart_from.
            stopped = self.run_main(root / "in", out, workflow, "preprocess")
            blockers = [row for row in stopped["workflow"]["plan"]["blockers"] if row["code"] == "stale_stage"]
            self.assertEqual(1, len(blockers))
            self.assertIn("SH_ORDER=6; the settings now give SH_ORDER=8", blockers[0]["message"])
            self.assertIn("workflow.restart_from to fodf_tissue", blockers[0]["message"])
            self.assertEqual([], stopped["executed"])

            # A preflight in another folder, planned on this one: it shows what would be set aside.
            workflow = dict(workflow, restart_from="fodf_tissue")
            preview = self.run_main(root / "in", root / "inspect", workflow, "inspect", "--state-from", str(out))
            plan = preview["workflow"]["plan"]
            self.assertEqual([], [row for row in plan["blockers"] if row["code"] in ("stale_stage", "restart_from")])
            self.assertEqual("fodf_tissue", preview["workflow"]["executor"]["nextStage"]["id"])
            self.assertEqual(["fodf_tissue"], preview["workflow"]["restart"]["stages"])
            self.assertIn("will set aside fodf_tissue and the SBCI results", " ".join(row["message"] for row in plan["warnings"]))
            self.assertTrue((out / "files" / "preprocessing_work" / "state" / "fodf_tissue.json").is_file())

            # The approved run sets them aside and runs the stage again.
            run = self.run_main(root / "in", out, workflow, "preprocess")
            folder = Path(run["workflow"]["restart"]["folder"])
            self.assertTrue((folder / "state" / "fodf_tissue.json").is_file())
            self.assertEqual(["fodf_tissue"], run["executed"])
            self.assertEqual([], [row for row in run["workflow"]["plan"]["blockers"] if row["code"] == "stale_stage"])

            # restart_from left in place acts on nothing once no finished stage is stale; the job's
            # plan before its calls (mode inspect) says so.
            finish(out / "files" / "preprocessing_work" / "state", "fodf_tissue", out / "files" / "preprocessing_work" / NAME,
                   settings=stage_settings("fodf_tissue", workflow, {}))
            again = self.run_main(root / "in", out, workflow, "inspect")
            self.assertEqual([], again["workflow"]["restart"]["stages"])
            self.assertIn("nothing is set aside", " ".join(row["message"] for row in again["workflow"]["plan"]["warnings"]))
            self.assertEqual(1, len(list((out / "files").glob("restart-*"))))

    def test_restart_from_names_a_preprocessing_stage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "in" / NAME / "dwi_pipeline").mkdir(parents=True)
            manifest = self.run_main(root / "in", root / "out", {"restart_from": "sbci"}, "inspect")
            self.assertIn("workflow.restart_from must be one of: dwi_correction,",
                          " ".join(row["message"] for row in manifest["issues"]))


@unittest.skipUnless(LINUX, "the job script runs on Linux")
class RestartJobScriptTests(unittest.TestCase):
    def test_a_finished_folder_whose_setting_changed_stops_before_sbci(self) -> None:
        """A finished folder's last manifest names SBCI as the next stage, and the job made no
        preprocessing call then, so a changed setting went straight to SBCI. The job now plans
        again first and stops."""
        with tempfile.TemporaryDirectory() as temp:
            root, out = Path(temp), Path(temp) / "out"
            workflow = {"preprocessing_config": ordinary.PROFILE, "stages": "all"}
            first = ordinary.run_job(root, out, workflow)
            self.assertEqual(0, first["exitCode"])
            again = ordinary.run_job(root, out, workflow, stale=True)
            self.assertEqual(1, again["exitCode"])
            self.assertIn("STOPPED (stale_stage): fodf_tissue changed.", again["errors"])
            calls = again["driverCalls"][len(first["driverCalls"]):]
            self.assertEqual([("inspect_input", "OUT", "inspect")], [(c["input"], c["output"], c["mode"]) for c in calls])
            self.assertNotIn("=== SBCI <TIME> ===", again["printed"])

    def test_a_cancelled_job_passes_sigterm_to_the_running_call(self) -> None:
        """Slurm sends a cancelled job's SIGTERM to the job script alone (checked on Longleaf),
        then SIGKILL to everything 30 s later: the call holding the stage lock must get the
        SIGTERM, or it is killed holding the lock and every later job here stops."""
        with tempfile.TemporaryDirectory() as temp:
            root, out = Path(temp), Path(temp) / "out"
            job = ordinary.run_job(root, out, {"preprocessing_config": ordinary.PROFILE}, cancel=True)
            self.assertTrue((out / "driver_got_sigterm").exists(), "the running call never got SIGTERM")
            self.assertEqual(143, job["exitCode"])

    def test_the_job_script_reads_the_summary_to_its_end(self) -> None:
        """summary prints issue and restart lines after the first; head would close the pipe on
        the python and put a BrokenPipeError traceback in the job log (seen on Longleaf)."""
        script = (ordinary.ROOT / "workflow" / "run_subject.sbatch").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"summary [^|\n]*\| *head", script))


if __name__ == "__main__":
    unittest.main()
