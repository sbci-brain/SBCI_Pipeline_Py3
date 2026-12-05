"""workflow.restart_from: set aside a stage's results and every later stage's, to run them again.

A finished stage is never redone, so a setting it used that has since changed stops the run
(stale_stage). One way forward is a new output folder; the other is restart_from, naming the
stale stage or an earlier one. It acts only on such a stop, so a run that goes on afterwards
finds nothing stale and leaves it alone, and nothing is deleted: everything set aside goes to
files/restart-<time>/ in the output folder.

The stages share one work tree, so what to set aside is told from the tree itself. Each
finished stage keeps a record of the tree in its marker (workTree); everything that appeared
after the last kept stage finished is set aside. A file that stage left and a later one moved
is moved back. A file it left that a later one changed or removed cannot be restored, and
restart_from then names the earlier stage to restart from instead. Restarting from the first
stage that ran sets the whole work tree aside; the next stage copies the input again.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from workflow.planner import STAGE_ORDER
from workflow.preprocessing_executor import execution_lock, work_tree_record, write_json_atomic

RESTART_STAGES = STAGE_ORDER[: STAGE_ORDER.index("sbci")]
# The SBCI stage's results, relative to the output folder: in it when the driver runs every
# stage, in sbci_output/ (and derivatives/) when workflow/run_subject.sbatch runs SBCI apart.
SBCI_RESULTS = ("files/work/{name}", "files/connectivity", "files/generated_sbci_config", "sbci_output", "derivatives")


def plan_restart(stage: str, stale: Sequence[str], output_dir: Path, name: str) -> dict[str, Any]:
    """What restart_from `stage` would set aside, given the stale stages; nothing if none is stale.

    "problem" says why it cannot be done here. Reads only."""
    plan: dict[str, Any] = {
        "from": stage, "stages": [], "problem": None, "retireWorkTree": False,
        "recreate": [], "moveBack": [], "setAside": [], "sbciResults": [],
    }
    if not stale:
        return plan
    earliest = min(stale, key=STAGE_ORDER.index)
    if STAGE_ORDER.index(stage) > STAGE_ORDER.index(earliest):
        plan["problem"] = (
            f"workflow.restart_from is {stage}, but {earliest} comes before it and ran with other settings: "
            f"restart from {earliest} or an earlier stage, or use a new output folder."
        )
        return plan
    state = output_dir / "files" / "preprocessing_work" / "state"
    markers = {
        item: json.loads((state / f"{item}.json").read_text(encoding="utf-8"))
        for item in STAGE_ORDER if (state / f"{item}.json").is_file()
    }
    plan["stages"] = [item for item in STAGE_ORDER[STAGE_ORDER.index(stage):] if item in markers]
    plan["sbciResults"] = [
        relative for relative in (value.format(name=name) for value in SBCI_RESULTS)
        if (output_dir / relative).exists() or (output_dir / relative).is_symlink()
    ]
    work = output_dir / "files" / "preprocessing_work" / name
    kept = [item for item in STAGE_ORDER[: STAGE_ORDER.index(stage)] if item in markers]
    if not kept:
        plan["retireWorkTree"] = work.is_dir()
        return plan
    last = kept[-1]
    base = markers[last].get("workTree")
    unrecorded = [item for item in [last, *plan["stages"]] if not markers[item].get("workTree")]
    if unrecorded:
        plan["problem"] = (
            f"{unrecorded[0]} finished without a record of the files it left (it ran under a release before "
            "20261204b), so this folder's results cannot be set aside one stage at a time: restart from the "
            "first stage that ran here, or use a new output folder."
        )
        return plan
    if any(markers[item]["workTree"]["takenAtNs"] < base["takenAtNs"] for item in plan["stages"]):
        plan["problem"] = (
            f"{last} ran again after a later stage had finished, so its files cannot be told apart from the "
            f"later ones: restart from an earlier stage than {last}, or use a new output folder."
        )
        return plan
    before = {path: tuple(entry) for path, entry in base["entries"].items()}
    current = work_tree_record(work)
    if current is None:
        plan["problem"] = f"The work tree {work} cannot be read whole; use a new output folder."
        return plan
    now = {path: tuple(entry) for path, entry in current["entries"].items()}
    created = [path for path in sorted(now) if path not in before]
    # A file moved keeps its size, time and inode, so one the kept stage left can be put back.
    moved_to = {now[path]: path for path in created if now[path][0] != "d"}
    damaged = []
    for path, entry in sorted(before.items()):
        if entry[0] == "d":
            if path not in now:
                plan["recreate"].append(path)
        elif path not in now and entry in moved_to:
            plan["moveBack"].append([moved_to[entry], path])
        elif now.get(path) != entry:
            damaged.append(path)
    if damaged:
        shown = ", ".join(damaged[:5]) + (f" and {len(damaged) - 5} more" if len(damaged) > 5 else "")
        plan["problem"] = (
            f"After {last} finished, a later stage changed or removed files it left ({shown}), so {last} "
            f"cannot be kept as it was: restart from {last} or an earlier stage, or use a new output folder."
        )
        return plan
    back = {source for source, _ in plan["moveBack"]}
    rest = {path for path in created if path not in back}
    plan["setAside"] = [path for path in sorted(rest) if not any(parent.as_posix() in rest for parent in Path(path).parents)]
    return plan


def perform_restart(plan: Mapping[str, Any], output_dir: Path, name: str) -> Path:
    """Carry out plan_restart's plan; returns the folder everything was moved to.

    The markers move last: a stage whose files were set aside but whose marker was not, if this
    stops part-way, reads as not finished and runs again."""
    destination = output_dir / "files" / f"restart-{time.strftime('%Y%m%dT%H%M%S')}"
    while destination.exists():
        destination = destination.with_name(destination.name + "-1")
    work = output_dir / "files" / "preprocessing_work" / name
    state = output_dir / "files" / "preprocessing_work" / "state"

    def move(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)

    with execution_lock(output_dir):
        destination.mkdir(parents=True)
        write_json_atomic(destination / "restart.json", {**plan, "state": "started"})
        if plan["retireWorkTree"]:
            move(work, destination / "work" / name)
        else:
            for path in plan["recreate"]:
                (work / path).mkdir(parents=True, exist_ok=True)
            for source, target in plan["moveBack"]:
                move(work / source, work / target)
            for path in plan["setAside"]:
                move(work / path, destination / "work" / name / path)
        for relative in plan["sbciResults"]:
            move(output_dir / relative, destination / relative)
        for stage in plan["stages"]:
            move(state / f"{stage}.json", destination / "state" / f"{stage}.json")
        write_json_atomic(destination / "restart.json", {**plan, "state": "done"})
    return destination


def describe_restart(plan: Mapping[str, Any], folder: Path | None = None) -> str:
    """One line for the plan's warnings and the job log."""
    what = ", ".join(plan["stages"]) + (" and the SBCI results" if plan["sbciResults"] else "")
    several = len(plan["stages"]) + bool(plan["sbciResults"]) > 1
    if folder is not None:
        return (f"workflow.restart_from {plan['from']}: set aside {what} in {folder}; "
                f"{'they run' if several else 'it runs'} again with the current settings.")
    return (f"workflow.restart_from {plan['from']}: the run will set aside {what} in files/restart-<time>/ "
            f"and run {'them' if several else 'it'} again.")
