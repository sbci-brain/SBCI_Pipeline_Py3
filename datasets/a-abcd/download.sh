#!/bin/bash
# Fetch one session of a-ABCD (OpenNeuro ds004097, licence CC0) as the input of one SBCI run:
# the T1w, the DWI and the first rest run with their sidecars, about 0.4 GB. Needs curl only.
#
#   bash datasets/a-abcd/download.sh IN_DIR [sub-<label>] [ses-<label>]
#
# IN_DIR is the run's input folder (the one that will hold sbci_local.json). Without a
# subject, the first one in the dataset's listing is taken; the session defaults to ses-01.
# Files already there and complete are kept.
set -u
[ $# -ge 1 ] || { sed -n '2,9p' "$0" >&2; exit 2; }
IN=$1
BUCKET=https://s3.amazonaws.com/openneuro.org
DS=ds004097
command -v curl >/dev/null 2>&1 || { echo "ERROR: curl is not installed" >&2; exit 2; }

SUB=${2:-}
if [ -z "$SUB" ]; then
    SUB=$(curl -sS -f "$BUCKET?list-type=2&prefix=$DS/sub-&delimiter=/" | grep -o "sub-[A-Za-z0-9]*/" | head -n 1)
    SUB=${SUB%/}
    [ -n "$SUB" ] || { echo "ERROR: could not list the subjects of $DS on OpenNeuro" >&2; exit 1; }
fi
SES=${3:-ses-01}
echo "a-ABCD ($DS): $SUB $SES -> $IN/$SUB/$SES"

failed=0
for f in anat/${SUB}_${SES}_T1w.json anat/${SUB}_${SES}_T1w.nii.gz \
         dwi/${SUB}_${SES}_dwi.json dwi/${SUB}_${SES}_dwi.bval dwi/${SUB}_${SES}_dwi.bvec dwi/${SUB}_${SES}_dwi.nii.gz \
         func/${SUB}_${SES}_task-rest_run-01_bold.json func/${SUB}_${SES}_task-rest_run-01_bold.nii.gz; do
    target=$IN/$SUB/$SES/$f
    mkdir -p "$(dirname "$target")" || exit 1
    case $f in *.nii.gz) [ -s "$target" ] && gzip -t "$target" 2>/dev/null && { echo "  kept    $f"; continue; } ;;
               *)        [ -s "$target" ] && { echo "  kept    $f"; continue; } ;;
    esac
    if curl -sS -f -o "$target.part" "$BUCKET/$DS/$SUB/$SES/$f" && mv "$target.part" "$target"; then
        case $f in *.nii.gz) gzip -t "$target" 2>/dev/null || { echo "  BROKEN  $f" >&2; failed=1; continue; } ;; esac
        echo "  fetched $f"
    else
        rm -f "$target.part"
        echo "  FAILED  $f" >&2
        failed=1
    fi
done
[ "$failed" -eq 0 ] || { echo "Some files are missing: run the same command again." >&2; exit 1; }
echo "Done. Next: put sbci_local.json into $IN (datasets/a-abcd/README.md)."
