#!/bin/bash -l
#SBATCH --job-name=sbci-subject
#SBATCH --nodes=1
#SBATCH --cpus-per-task=16
#SBATCH --mem=64g
#SBATCH --time=48:00:00
# Run one subject end to end: every preprocessing stage, one run_pipeline.py call per stage,
# then the SBCI stage, all inside the sbci-full image (FSL, ANTs, MRtrix3, FreeSurfer, Synb0,
# Octave, both Python environments). FSFast, the fMRI stage, fits with the image's Octave. A
# profile with FSFAST_ENGINE=matlab (the historical ones) takes MATLAB from this machine instead
# (R2018b validated): have `matlab` on PATH (on a cluster, e.g. `module load apptainer matlab/2018b`
# before submitting; Slurm passes PATH on to the job; another release runs with a warning). A run for structural connectivity alone
# ("sc_only": true under "workflow" in sbci_local.json) has no fMRI stage: it needs no
# resting-state BOLD, and produces no FC.
# Needs Apptainer (clusters, Linux, WSL) or Docker, and the image (workflow/get_image.sbatch,
# once). Apptainer is used where it is on PATH; SBCI_CONTAINER=docker or =apptainer chooses.
# Start it with submit.sh (sbatch where there is Slurm, a background job elsewhere):
#
#   bash <pipeline>/workflow/submit.sh --output=<OUTPUT_DIR>/slurm-%j.out \
#     <pipeline>/workflow/run_subject.sbatch <INPUT_DIR> <OUTPUT_DIR>
#
# INPUT_DIR holds one subject folder and sbci_local.json (mode "preprocess", approved
# true; see datasets/README.md). OUTPUT_DIR must exist; a rerun on the same OUTPUT_DIR resumes
# after the last completed stage. Neither may be under a folder listed in SBCI_READONLY_ROOTS
# (colon-separated; a site sets it so shared data is never used as a run folder).
# Connectivity ends up in OUTPUT_DIR/sbci_output/files/work/<subject>/dwi_pipeline/sbci_connectome.
#
# Preflight first, in seconds (same environment and input, mode "inspect"; prints readiness,
# each stage's missing commands and any blockers; writes OUTPUT_DIR/inspect):
#
#   bash <pipeline>/workflow/run_subject.sbatch --inspect <INPUT_DIR> <OUTPUT_DIR>
set -uo pipefail
# `readlink -m` for any machine (macOS has no -m): the real path of the nearest folder that
# exists, plus the rest of the path.
real_path() {
    local p=$1 rest="" d
    case $p in /*) ;; *) p=$PWD/$p ;; esac
    while [ ! -d "$p" ]; do rest=/$(basename "$p")$rest; p=$(dirname "$p"); done
    d=$(cd "$p" && pwd -P)
    echo "${d%/}$rest"
}

INSPECT=""
[ "${1:-}" = "--inspect" ] && { INSPECT=1; shift; }
usage="usage: run_subject.sbatch [--inspect] INPUT_DIR OUTPUT_DIR"
for path in "${1:?$usage}" "${2:?$usage}"; do
    # -m, not -f: -f prints nothing for a path with missing parents, skipping the check.
    real=$(real_path "$path")
    IFS=: read -ra protected <<< "${SBCI_READONLY_ROOTS:-}"
    for root in ${protected[@]+"${protected[@]}"}; do
        [ -n "$root" ] || continue
        case "$real/" in
            "${root%/}"/*) echo "ERROR: refusing a path under $root ($path): SBCI_READONLY_ROOTS marks it read-only." >&2; exit 2 ;;
        esac
    done
done
IN=$(real_path "$1")
OUT=$(real_path "$2")
[ -s "$IN/sbci_local.json" ] || { echo "ERROR: $IN/sbci_local.json is missing." >&2; exit 2; }
[ -d "$OUT" ] || { echo "ERROR: output folder $OUT does not exist." >&2; exit 2; }

# This folder: from submit.sh, else the one this script is in (sbatch runs a copy of the
# script from Slurm's spool folder, so there it must come from submit.sh).
here=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PIPELINE=${SBCI_PIPELINE:-$here}
[ -f "$PIPELINE/workflow/submit.sh" ] || { echo "ERROR: cannot find the pipeline folder; start this job with workflow/submit.sh, which sets SBCI_PIPELINE." >&2; exit 2; }
source "$PIPELINE/workflow/runtime_env.sh"
# A run with workflow.sc_only takes no MATLAB from this machine. Read here without Python, which
# this machine may not have; the pipeline reads the setting itself, inside the image.
SBCI_NO_MATLAB=""
grep -Eq '"sc_only"[[:space:]]*:[[:space:]]*true' "$IN/sbci_local.json" && SBCI_NO_MATLAB=1
# A profile with FSFAST_ENGINE=matlab wants this machine's MATLAB: only then is a missing one
# worth a warning here (the preflight blocks on it either way). Read the same way, without Python.
SBCI_WANTS_MATLAB=""
profile_file=$(sed -n 's/.*"preprocessing_config"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$IN/sbci_local.json" | head -1)
case $profile_file in ""|/*|"~"*) ;; *) [ -f "$PIPELINE/$profile_file" ] && profile_file=$PIPELINE/$profile_file ;; esac
[ -z "$SBCI_NO_MATLAB" ] && [ -f "$profile_file" ] \
    && grep -Eq "^[[:space:]]*(export[[:space:]]+)?FSFAST_ENGINE=[\"']?matlab" "$profile_file" && SBCI_WANTS_MATLAB=1
# Outside the image this script runs again inside it, seeing the run's folders, the subject
# data and every file or folder sbci_local.json names (the licence, the profile).
# ponytail: paths split on spaces.
in_image run_subject.sbatch "$IN" "$OUT" "$IN"/*/ $(grep -o '"/[^"]*"' "$IN/sbci_local.json" | tr -d '"') \
    -- ${INSPECT:+--inspect} "$IN" "$OUT"
image_environment
SIF=${SBCI_IMAGE_FILE:-$SBCI_IMAGE} CONTAINER_VERSION=$SBCI_IMAGE
# FSFast's MATLAB code, without relying on the account's ~/matlab/startup.m.
[ -n "${FREESURFER_HOME:-}" ] && export MATLABPATH="$FREESURFER_HOME/fsfast/toolbox:$FREESURFER_HOME/matlab${MATLABPATH:+:$MATLABPATH}"
mkdir -p "$OUT/logs" "$OUT/sbci_input"
cd "$PIPELINE" || exit 2
# Mode "self_test" (workflow/sbci_self_test.example.json as sbci_local.json): one call that
# checks the image's tools and this folder's own data. No subject, no licence, no MATLAB;
# under a minute. Nothing below applies to it.
MODE=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("mode", ""))' "$IN/sbci_local.json")
if [ "$MODE" = self_test ]; then
    python3 run_pipeline.py --input "$IN" --output "$OUT" > "$OUT/logs/self_test.json" 2> "$OUT/logs/self_test.err"
    rc=$?
    python3 - "$OUT/local_adapter_manifest.json" <<'PY' || rc=1
import json, sys
m = json.load(open(sys.argv[1]))
test = m.get("selfTest") or {}
for name, check in (test.get("checks") or {}).items():
    ok = check.get("ready") if isinstance(check, dict) else check
    print(f"  {name:<28} {'ok' if ok else 'FAILED'}")
for i in m.get("issues", []):
    print("  issue:", i.get("code"), i.get("message", "")[:300])
print("self-test", "passed" if test.get("ready") else "FAILED", f"(status {m.get('status')})")
sys.exit(0 if test.get("ready") else 1)
PY
    [ "$rc" -eq 0 ] || echo "See $OUT/logs/self_test.err and $OUT/logs/runtime_self_test.log." >&2
    exit "$rc"
fi
# workflow.stages: all | preprocess | tractography | fc.
STAGES=$(python3 -c 'import json, sys; print((json.load(open(sys.argv[1])).get("workflow") or {}).get("stages", "all"))' "$IN/sbci_local.json")
# The SBCI stage's own config, written now so a contradiction stops the job before hours
# of preprocessing rather than after.
python3 - "$IN/sbci_local.json" "$OUT/sbci_input/sbci_local.json" <<'PY' || exit 2
import json, sys
from workflow.workflow_executor import sbci_stage_config
try:
    sbci = sbci_stage_config(json.load(open(sys.argv[1])))
except RuntimeError as exc:
    sys.exit(f"ERROR: {exc}")
json.dump(sbci, open(sys.argv[2], "w"), indent=2)
PY
# workflow.sc_only: "sc_only" for a run that makes structural connectivity only (no fMRI stage,
# no FC), else empty. The call above has stopped the job if the setting is not true or false.
SC_ONLY=$(python3 -c 'import json, sys; print("sc_only" if (json.load(open(sys.argv[1])).get("workflow") or {}).get("sc_only") is True else "")' "$IN/sbci_local.json")

# plan_only OUTPUT_DIR LOG_NAME [ARGS]: one call in mode "inspect" on this run's subject and
# settings. It plans and runs no stage; its manifest goes to OUTPUT_DIR.
plan_only() {
    local scratch="$OUT/inspect_input" subject
    mkdir -p "$scratch"
    for subject in "$IN"/*/; do ln -sfn "${subject%/}" "$scratch/$(basename "$subject")"; done
    python3 - "$IN/sbci_local.json" "$scratch/sbci_local.json" <<'PY'
import json, sys
config = json.load(open(sys.argv[1]))
config.update(mode="inspect", approved=False)
json.dump(config, open(sys.argv[2], "w"), indent=2)
PY
    python3 run_pipeline.py --input "$scratch" --output "$1" "${@:3}" > "$OUT/logs/$2.json" 2> "$OUT/logs/$2.err"
}

if [ -n "$INSPECT" ]; then
    # Planned on this folder's finished stages: a setting changed since they ran is shown here.
    plan_only "$OUT/inspect" inspect --state-from "$OUT"
    rc=$?
    python3 - "$OUT/inspect/local_adapter_manifest.json" <<'PY' || exit 1
import json, sys
m = json.load(open(sys.argv[1]))
plan = (m.get("workflow") or {}).get("plan") or {}
print("status", m.get("status"), "readyToRun", plan.get("readyToRun"))
if plan.get("scOnly"):
    print(" ", plan.get("scOnlyNote"))
for s in plan.get("stages", []):
    missing = s.get("missingCommands") or []
    print(f"  {s['id']:<22} {s.get('state')}", "MISSING: " + " ".join(missing) if missing else "")
from workflow.gradient_orientation import manifest_line
if manifest_line(m):
    print(" ", manifest_line(m))
for b in plan.get("blockers") or []:
    print("  blocker:", b)
for w in plan.get("warnings") or []:
    print("  warning:", w.get("message", ""))
for i in m.get("issues", []):
    print("  issue:", i.get("code"), i.get("message", "")[:300])
sys.exit(0 if plan.get("readyToRun") else 1)
PY
    exit "$rc"
fi

echo "host=$(hostname) job=${SLURM_JOB_ID:-none} pipeline=$PIPELINE stages=$STAGES${SC_ONLY:+ sc_only=true} started=$(date -Is)"
# The saved configuration, next to the outputs, so the run can be repeated.
mkdir -p "$OUT/config"
cp "$IN/sbci_local.json" "$OUT/config/sbci_local.json"
# Each start's copy is kept as well, so a folder whose settings changed between starts
# shows it: the copy above is the latest only.
HISTORY="$OUT/config/history/$(date +%Y%m%dT%H%M%S)${SLURM_JOB_ID:+-$SLURM_JOB_ID}"
mkdir -p "$HISTORY"
cp "$IN/sbci_local.json" "$HISTORY/"
# The profile: a path, or one in this folder by its relative name (datasets/adni/profile.conf).
PROFILE=$(python3 -c 'import json, sys
from workflow.workflow_executor import profile_path
print(profile_path((json.load(open(sys.argv[1])).get("workflow") or {}).get("preprocessing_config")) or "")' "$IN/sbci_local.json")
[ -s "$PROFILE" ] && cp "$PROFILE" "$OUT/config/" && cp "$PROFILE" "$HISTORY/"
# The code this job runs: one hash over every file of the pipeline (not the image, not caches).
PIPELINE_VERSION="$(basename "$PIPELINE")@$(find run_pipeline.py pipeline preprocessing corrections workflow datasets data -type f ! -path '*/__pycache__/*' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-12)"
printf '{"pipeline": "%s", "pipeline_version": "%s", "container": "%s", "container_version": "%s", "stages": "%s"}\n' \
    "$PIPELINE" "$PIPELINE_VERSION" "$SIF" "$CONTAINER_VERSION" "$STAGES" > "$OUT/config/versions.json"
# Which profile, its DATASET_NAME, and whether a validation record covers it
# (validated, untested or modified: datasets/README.md). An SC-only run also says that it is
# one and that it produces no FC; an ordinary run says what fits FSFast (fsfast_engine).
python3 - "$IN/sbci_local.json" "$OUT/config/versions.json" "$SC_ONLY" <<'PY'
import json, sys
from workflow.workflow_executor import fsfast_engine, profile_record
versions = json.load(open(sys.argv[2]))
workflow = json.load(open(sys.argv[1])).get("workflow") or {}
versions.update(profile_record(workflow.get("preprocessing_config")))
if sys.argv[3]:
    versions.update(sc_only=True, functional_connectivity=False)
else:
    try:
        versions.update(fsfast_engine=fsfast_engine(workflow))
    except RuntimeError:
        versions.update(fsfast_engine=None)  # the preflight blocks such a profile
json.dump(versions, open(sys.argv[2], "w"))
PY

# Prints the warnings of a run's manifest (an untested profile, unexpected shells) and the
# storage order of its DWI, which decides how the gradient table is turned. Once per job.
warned=""
warnings() {
    [ -z "$warned" ] && [ -s "$1" ] || return 0
    warned=1
    python3 - "$1" <<'PY'
import json, sys
from workflow.gradient_orientation import manifest_line
manifest = json.load(open(sys.argv[1]))
plan = (manifest.get("workflow") or {}).get("plan") or {}
for w in plan.get("warnings") or []:
    print("WARNING:", w.get("message", ""))
if manifest_line(manifest):
    print(manifest_line(manifest))
PY
}

# Prints "<status> <stage> <state> <next pending stage>" from a run's manifest, and a fifth
# word, sc_only, when its plan is that of an SC-only run. Issue and restart lines follow, so a
# caller takes the first line with awk, which reads them all: head would close the pipe on the
# python, and its BrokenPipeError traceback would land in the job log.
summary() {
    python3 - "$1" <<'PY'
import json, sys
m = json.load(open(sys.argv[1]))
w = m.get("workflow") or {}
e = w.get("execution") or {}
plan = w.get("plan") or {}
nxt = next((s["id"] for s in plan.get("stages", []) if s.get("state") != "complete"), "")
print(m.get("status"), e.get("stage"), e.get("state"), nxt or "-", *(["sc_only"] if plan.get("scOnly") else []))
for i in m.get("issues", []):
    print("  issue:", i.get("code"), i.get("message", "")[:300])
r = w.get("restart") or {}
if r.get("folder"):
    print("  restart_from:", r["from"], "set aside", ", ".join(r["stages"]), "in", r["folder"])
PY
}

# A cancelled job, or one at its time limit, gets SIGTERM in this script alone, not in the calls
# it makes (Slurm on Longleaf, checked 2026-12-05), and SIGKILL everywhere 30 s later. A call
# killed so leaves the stage lock behind and stops every later job in this folder. So each long
# call runs in the background and is waited on, and SIGTERM is passed to it: the pipeline stops
# its command and removes the lock before the job ends.
child=""
trap '[ -n "$child" ] && kill -TERM "$child" 2>/dev/null && wait "$child"; exit 143' TERM
run_call() { "$@" & child=$!; wait "$child"; local rc=$?; child=""; return "$rc"; }

# Preprocessing stages, one per call, until the next stage is SBCI.
next=""
if [ -s "$OUT/local_adapter_manifest.json" ]; then
    # A folder used before: plan again with this job's settings first, running nothing. The last
    # job's next stage does not hold (a setting changed since, or the other workflow.sc_only),
    # and a preprocessing call is never made when the next stage is SBCI, so without this a
    # folder whose preprocessing finished would go to SBCI however its settings had changed.
    echo "=== planning again with this job's settings $(date -Is) ==="
    plan_only "$OUT" replan
    warnings "$OUT/local_adapter_manifest.json"
    python3 - "$OUT/local_adapter_manifest.json" <<'PY' || exit 1
import json, sys
plan = (json.load(open(sys.argv[1])).get("workflow") or {}).get("plan") or {}
stops = [b for b in plan.get("blockers") or [] if b.get("code") in ("stale_stage", "profile_mismatch", "restart_from")]
for b in stops:
    print(f"STOPPED ({b['code']}): {b['message']}", file=sys.stderr)
sys.exit(1 if stops else 0)
PY
    next=$(summary "$OUT/local_adapter_manifest.json" | awk 'NR == 1 {print $4}')
fi
for i in $(seq 1 10); do
    [ "$next" = sbci ] && break
    echo "=== preprocessing call $i $(date -Is) ==="
    run_call python3 run_pipeline.py --input "$IN" --output "$OUT" > "$OUT/logs/call_$i.json" 2> "$OUT/logs/call_$i.err"
    rc=$?
    summary "$OUT/local_adapter_manifest.json"
    warnings "$OUT/local_adapter_manifest.json"
    if [ "$rc" -ne 0 ]; then
        echo "STOPPED: preprocessing call $i failed (rc=$rc); see the issue above and $OUT/logs/." >&2
        exit 1
    fi
    # A blocked call ran no stage, and the next one would be blocked the same way.
    if [ "$(summary "$OUT/local_adapter_manifest.json" | awk 'NR == 1 {print $1}')" = documented_blocked_local_preflight ]; then
        echo "STOPPED: preprocessing call $i was blocked before any stage ran; see the issue above." >&2
        exit 1
    fi
    next=$(summary "$OUT/local_adapter_manifest.json" | awk 'NR == 1 {print $4}')
done
[ "$next" = sbci ] || { echo "STOPPED: preprocessing did not reach the SBCI stage (next: $next)." >&2; exit 1; }
if [ "$STAGES" = preprocess ]; then
    echo "preprocessing complete; SBCI not requested (workflow.stages=preprocess). finished=$(date -Is) rc=0"
    exit 0
fi

# SBCI stage, on the completed work tree.
WORK="$OUT/files/preprocessing_work"
SUBJ=$(find "$WORK" -mindepth 1 -maxdepth 1 -type d ! -name state -printf "%f\n" | head -1)
SBCI_IN="$OUT/sbci_input"  # its sbci_local.json was written at the start
ln -sfn "$WORK/$SUBJ" "$SBCI_IN/$SUBJ"
echo "=== SBCI $(date -Is) ==="
# The SBCI stage runs on the image's SBCI Python, with that environment's commands first on PATH.
run_call env PATH="$(dirname "$SBCI_CORE_PY"):$PATH" "$SBCI_CORE_PY" \
    run_pipeline.py --input "$SBCI_IN" --output "$OUT/sbci_output" > "$OUT/logs/sbci.json" 2> "$OUT/logs/sbci.err"
rc=$?
summary "$OUT/sbci_output/local_adapter_manifest.json"
ls -la "$OUT/sbci_output/files/work/$SUBJ/dwi_pipeline/sbci_connectome/" 2>/dev/null | grep -E "\.mat$"
# An SC-only run whose SBCI stage completed says in plain words that it is whole without FC.
[ -n "$SC_ONLY" ] && summary "$OUT/sbci_output/local_adapter_manifest.json" | awk 'NR == 1' | grep -q "^completed_official_runtime sbci complete " \
    && echo "SC-only run (workflow.sc_only): the structural connectivity above is the whole result; no FC was asked for and none was produced."
# Optional: with the `sbci` analysis package installed (or its source folder named in
# SBCI_ANALYSIS_PACKAGE), also write its .h5 files and QC page. The pipeline's own results are
# the .mat files listed above and need no such package.
[ -n "${SBCI_ANALYSIS_PACKAGE:-}" ] && export PYTHONPATH="$SBCI_ANALYSIS_PACKAGE${PYTHONPATH:+:$PYTHONPATH}"
if [ "$rc" -eq 0 ] && ! python3 -c 'import sbci' 2>/dev/null; then
    echo "The sbci analysis package is not installed: no .h5 files or QC page (the .mat results are complete)."
elif [ "$rc" -eq 0 ]; then
    # The sbci package's files (<subject>_sc.h5 / _fc.h5) and QC page, as the notebooks write them.
    export MPLBACKEND=Agg
    python3 -m sbci convert "$OUT/sbci_output/files/work/$SUBJ/dwi_pipeline/sbci_connectome" --subject "$SUBJ" \
        --out "$OUT/derivatives" --pipeline-version "$PIPELINE_VERSION" --container-version "$CONTAINER_VERSION" \
        ${PROFILE:+--config "$PROFILE"} > "$OUT/logs/convert.json" 2> "$OUT/logs/convert.err" || rc=$?
    H5=()
    [ -s "$OUT/derivatives/${SUBJ}_sc.h5" ] && H5+=(--sc "$OUT/derivatives/${SUBJ}_sc.h5")
    [ -s "$OUT/derivatives/${SUBJ}_fc.h5" ] && H5+=(--fc "$OUT/derivatives/${SUBJ}_fc.h5")
    python3 -m sbci qc "${H5[@]}" --run-dir "$OUT" --out "$OUT/qc" > "$OUT/logs/qc.json" 2> "$OUT/logs/qc.err" \
        || echo "QC flagged a check: see $OUT/qc/index.html"
    ls "$OUT/derivatives" "$OUT/qc/index.html" 2>/dev/null
fi
echo "finished=$(date -Is) rc=$rc"
exit "$rc"
