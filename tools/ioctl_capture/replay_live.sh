#!/bin/sh
# Replays the recorded stock workloads against the loaded nvidia_rs and diffs the ioctl
# transcript with NV_RS_REPLAY_GOLDEN (default: captures/golden/stock-620.73.04.json).
#
#   sh tools/ioctl_capture/replay_live.sh            # fail on a divergence not in captures/baseline/
#   sh tools/ioctl_capture/replay_live.sh --update   # accept current divergences after a complete replay
#
# Unified ga10x requires a stock 580 golden selected explicitly; its captures and
# comparison baselines go to ours-580 and baseline-580, preserving the R620 files.
# NV_RS_REPLAY_MODULE selects the expected candidate (default kernel-open/nvidia_rs.ko).
# NV_RS_CUDA_LIBDIR selects isolated R580 libraries and its paired nvidia-smi.
# Needs nvidia_rs loaded and healthy (tools/dev_health.sh). It only opens the driver's nodes
# like any CUDA program; it never swaps drivers. Each invocation writes to a private,
# run-specific artifact directory. PCI-pinned captures are rejected because this wrapper's
# golden and baseline describe the unpinned device-zero workload.
set -u
usage() {
    cat <<'EOF'
usage: replay_live.sh [--update]
       replay_live.sh --help | -h

Replay nvidia-smi -L, nvidia-smi and cuda-basic against the loaded driver.
By default, compare with the unpinned device-zero stock capture and fail on new divergences.
--update replaces the baselines with current divergences after a complete replay.

PCI-pinned captures require the private stock/candidate workflow.
Unified GA10x requires an explicit stock 580.178.04 golden:
  NV_RS_REPLAY_GOLDEN   Golden JSON path.
  NV_RS_REPLAY_MODULE   Validated candidate module (default kernel-open/nvidia_rs.ko).
  NV_RS_CUDA_LIBDIR     Optional isolated libraries and paired nvidia-smi.
EOF
}
case "$#" in
    0) ;;
    1)
        case "$1" in
            --update) ;;
            --help|-h) usage; exit 0 ;;
            *) echo "unrecognized argument: $1" >&2; usage >&2; exit 2 ;;
        esac
        ;;
    *) echo "expected no arguments or one supported option" >&2; usage >&2; exit 2 ;;
esac
umask 077
cd "$(dirname "$0")/../.." || exit 2
if [ -n "${NV_CAPTURE_PCI_BUS_ID:-}" ]; then
    echo "refusing PCI-pinned live replay: this wrapper uses the unpinned device-zero golden and baseline; use the documented private stock/candidate workflow" >&2
    exit 2
fi
GOLDEN=${NV_RS_REPLAY_GOLDEN:-captures/golden/stock-620.73.04.json}
[ -f "$GOLDEN" ] || { echo "missing golden capture: $GOLDEN" >&2; exit 2; }
[ -d /sys/module/nvidia_rs ] || { echo "nvidia_rs is not loaded"; exit 1; }
CAPTURE_DIR=ours
BASELINE_DIR=baseline
LIBDIR=
SMI=nvidia-smi
validate_golden() {
    python3 - "$GOLDEN" "${1:-}" <<'PY'
import sys

sys.path.insert(0, "tools")
from cuda_preflight import load_golden, stock_version

path, required_version = sys.argv[1:]
baseline = load_golden(path)
if baseline["error"]:
    sys.exit(f"refusing CUDA replay: cannot read baseline {path!r}: {baseline['error']}")
driver = baseline["driver"]
if required_version and stock_version(driver) != required_version:
    sys.exit(f"refusing CUDA replay: baseline driver metadata must identify stock {required_version}; got {driver!r} in {path!r}")
print(f"replay baseline: {path!r}; driver metadata: {driver!r}")
PY
}
PARAMS=/sys/module/nvidia_rs/parameters
ga10x=N
if [ -f "$PARAMS/ga10x_gsp" ]; then
    ga10x=$(cat "$PARAMS/ga10x_gsp") || exit 1
fi
case "$ga10x" in
    Y|1)
        rm_api=$(cat "$PARAMS/rm_api") || { echo "cannot read the loaded RM client ABI" >&2; exit 1; }
        version=$(cat "$PARAMS/driver_version") || { echo "cannot read the reported driver version" >&2; exit 1; }
        if [ -z "$version" ] || [ "$version" = '(null)' ]; then
            case "$rm_api" in
                580) version=580.178.04 ;;
                620) version=620.73.04 ;;
            esac
        fi
        case "$version" in 580.*) version_ok=1 ;; *) version_ok=0 ;; esac
        if [ "$rm_api" != 580 ] || [ "$version_ok" -ne 1 ]; then
            echo "refusing CUDA replay: unified ga10x requires rm_api=580 and 580.x userspace; loaded rm_api=$rm_api, reported driver_version=$version" >&2
            exit 1
        fi
        if [ -z "${NV_RS_REPLAY_GOLDEN:-}" ]; then
            echo "refusing CUDA replay: unified ga10x needs an explicit stock 580 baseline; set NV_RS_REPLAY_GOLDEN to its JSON file (the default baseline is stock 620)" >&2
            exit 1
        fi
        validate_golden 580.178.04 || exit 1
        expected_module=${NV_RS_REPLAY_MODULE:-kernel-open/nvidia_rs.ko}
        LIBDIR=${NV_RS_CUDA_LIBDIR:-}
        if [ -n "$LIBDIR" ]; then
            case "$LIBDIR" in /*) ;; *) LIBDIR="$(pwd)/$LIBDIR" ;; esac
            LIBDIR=$(CDPATH= cd "$LIBDIR" && pwd -P) || exit 1
            python3 tools/cuda_preflight.py --module "$expected_module" --golden "$GOLDEN" --libdir "$LIBDIR" || exit "$?"
            SMI=$LIBDIR/nvidia-smi
            [ -x "$SMI" ] || { echo "refusing CUDA replay: isolated userspace needs its paired executable $SMI" >&2; exit 1; }
            echo "replay userspace: libraries=$LIBDIR; nvidia-smi=$SMI"
        else
            # sudo clears LD_LIBRARY_PATH for capture; inspect that same default loader environment.
            LD_LIBRARY_PATH= python3 tools/cuda_preflight.py --module "$expected_module" --golden "$GOLDEN" || exit "$?"
        fi
        CAPTURE_DIR=ours-580
        BASELINE_DIR=baseline-580
        ;;
    *) validate_golden || exit 1 ;;
esac
[ ! -f tools/dev_health.sh ] || sh tools/dev_health.sh pre >/dev/null 2>&1 || { echo "dev_health pre failed; not replaying"; exit 1; }
UPDATE=
[ "${1:-}" = "--update" ] && UPDATE=1
mkdir -p captures/ours "captures/$CAPTURE_DIR" || exit 2
command -v flock >/dev/null 2>&1 || {
    echo "flock is required to serialize live replay in one checkout" >&2
    exit 2
}
# Keep this lock file in place: replacing it would let a new process lock a
# different inode while this invocation still owns the old one.  The descriptor
# stays inherited by capture and comparison children, so a surviving child
# keeps the handoff fail-closed if this parent is interrupted.
lock_path="$PWD/captures/ours/.replay.lock"
exec 9>>"$lock_path" || {
    echo "could not open the live-replay lock" >&2
    exit 2
}
flock -n 9 || {
    echo "another live replay is running in this checkout; refusing to overlap" >&2
    exit 2
}
[ "/proc/$$/fd/9" -ef "$lock_path" ] || {
    echo "live-replay lock file was replaced; refusing a split lock" >&2
    exit 2
}
run_dir=$(mktemp -d "$PWD/captures/$CAPTURE_DIR/replay.XXXXXX") || {
    echo "could not create a private replay artifact directory" >&2
    exit 2
}
echo "replay artifacts: $run_dir"
rc=0
completed=
for name in nvidia-smi-L nvidia-smi cuda-basic; do
    case "$name" in
        nvidia-smi-L) set -- "$SMI" -L ;;
        nvidia-smi) set -- "$SMI" ;;
        cuda-basic) set -- python3 tools/ioctl_capture/cuda_basic.py ;;
    esac
    NV_CAPTURE_ROOT="$run_dir" \
        NV_CAPTURE_UVM_ABI="${rm_api:-${NV_CAPTURE_UVM_ABI:-}}" NV_CAPTURE_LIBRARY_PATH="$LIBDIR" NV_CAPTURE_ALLOW_WORKLOAD_FAIL=0 CAPTURE_SUDO='sudo -n' \
        sh tools/ioctl_capture/capture_stock.sh run "$name" -- "$@"
    result=$?
    case "$result" in
        124|137)
            echo "$name timed out or was killed (exit $result); stopping replay." >&2
            exit "$result"
            ;;
        0) ;;
        *) rc=1; continue ;;
    esac
    if [ ! -s "$run_dir/$name.jsonl" ]; then
        echo "$name produced no ioctl capture" >&2
        rc=1
        continue
    fi
    verdict="$run_dir/$name.verdict"
    if [ ! -s "$verdict" ] || ! grep -q '^exit=0 ' "$verdict"; then
        echo "workload failed for $name; retaining stdout/stderr and refusing to diff or update baseline" >&2
        rc=1
        continue
    fi
    completed="$completed $name"
done
if [ "$rc" -eq 0 ] && [ -n "$UPDATE" ]; then
    python3 tools/ioctl_capture/replay_diff.py update-baselines "$GOLDEN" \
        "$run_dir" "captures/$BASELINE_DIR"
    exit "$?"
fi
for name in $completed; do
    [ -s "$run_dir/$name.jsonl" ] || continue
    baseline="captures/$BASELINE_DIR/$name.json"
    set --
    if [ -f "$baseline" ]; then
        set -- --baseline "$baseline"
    fi
    python3 tools/ioctl_capture/replay_diff.py diff "$GOLDEN" "$name" \
        "$run_dir/$name.jsonl" "$@" || rc=1
done
exit $rc
