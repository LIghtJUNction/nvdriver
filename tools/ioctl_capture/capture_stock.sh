#!/bin/sh
# Swaps the laptop GPU to the stock NVIDIA open modules, records userspace ioctls, swaps back.
#
#   sh tools/ioctl_capture/capture_stock.sh swap      # unload nvidia_rs, load stock nvidia + nvidia-uvm
#   sh tools/ioctl_capture/capture_stock.sh run NAME -- CMD...   # record CMD into captures/NAME.jsonl
#   sh tools/ioctl_capture/capture_stock.sh restore   # unload stock, reload nvidia_rs via dev_reload.sh
# NV_CAPTURE_LIBRARY_PATH optionally sets the workload's LD_LIBRARY_PATH after sudo.
#
# Needs the stock modules built for the running kernel (STOCK_SRC, default
# ../nvidia-open-620.73.04/kernel-open) and the user's explicit approval for the swap.
# Swap and restore use NV_RS_DEV_RELOAD_BDF to select the laptop's only NVIDIA GPU.
# The automated restore is the legacy R620 path. Both swap and restore reject a
# candidate without its explicit R620 experiment parameter before changing drivers.
# Never reset the GPU or reboot from here. A command that times out is a stop signal.
set -u
cd "$(dirname "$0")/../.." || exit 2
STOCK_SRC=${STOCK_SRC:-$(pwd)/../nvidia-open-620.73.04/kernel-open}
SHIM_DIR=captures/.build
mkdir -p captures "$SHIM_DIR"

bounded() { # bounded SECONDS CMD...: run, report and fail if it does not return in time
    t=$1; shift
    "$@" &
    pid=$!
    i=0
    while kill -0 "$pid" 2>/dev/null && [ "$i" -lt "$t" ]; do sleep 1; i=$((i + 1)); done
    if kill -0 "$pid" 2>/dev/null; then
        echo "'$*' did not return after ${t}s (pid $pid left running); stopping here."
        return 1
    fi
    wait "$pid"
}

# Keep upstream's capture-only variable as a fallback for existing callers.
NV_RS_DEV_RELOAD_BDF=${NV_RS_DEV_RELOAD_BDF:-${NV_RS_CAPTURE_BDF:-}}
export NV_RS_DEV_RELOAD_BDF

capture_target() {
    target=${NV_RS_DEV_RELOAD_BDF:-}
    if ! printf '%s\n' "$target" | grep -qxE '[0-9a-f]{4,8}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]'; then
        echo "set NV_RS_DEV_RELOAD_BDF to the GPU selected for capture" >&2
        return 2
    fi
    found=0
    for pci in /sys/bus/pci/devices/*; do
        [ -r "$pci/vendor" ] && [ -r "$pci/class" ] || continue
        vendor=$(cat "$pci/vendor") && class=$(cat "$pci/class") || return 1
        case "$vendor:$class" in
            0x10de:0x03*)
                if [ "${pci##*/}" != "$target" ]; then
                    echo "refusing stock swap: another NVIDIA GPU is present at ${pci##*/}" >&2
                    return 2
                fi
                found=1
                ;;
        esac
    done
    [ "$found" -eq 1 ] || { echo "selected NVIDIA GPU $target is unavailable" >&2; return 2; }
}

restore_preflight() {
    candidate=kernel-open/nvidia_rs.ko
    [ -f "$candidate" ] || { echo "build $candidate before switching drivers" >&2; return 2; }
    if ! parameters=$(modinfo -p "$candidate"); then
        echo "refusing R620 restore: cannot inspect candidate module parameters" >&2
        return 2
    fi
    if ! printf '%s\n' "$parameters" | grep -q '^experimental_r620_ada:'; then
        echo "refusing R620 restore: this candidate does not expose experimental_r620_ada. The unified R580 candidate needs matched R580 userspace and a separately validated restore path; no driver change was attempted." >&2
        return 2
    fi
}

case "${1:-}" in
swap)
    sh tools/dev_health.sh pre || exit 1
    capture_target || exit "$?"
    for m in nvidia.ko nvidia-uvm.ko; do
        [ -f "$STOCK_SRC/$m" ] || { echo "missing $STOCK_SRC/$m"; exit 2; }
    done
    restore_preflight || exit "$?"
    sh tools/dev_reload.sh --unload-only || exit "$?"
    for m in nvidia_uvm nvidia; do
        [ -e "/sys/module/$m" ] || continue
        bounded 90 sudo rmmod "$m" || exit 1
    done
    bounded 120 sudo insmod "$STOCK_SRC/nvidia.ko" || exit 1
    bounded 60 sudo insmod "$STOCK_SRC/nvidia-uvm.ko" || exit 1
    sleep 2
    ls -l /dev/nvidia* && cat /proc/driver/nvidia/version
    ;;
run)
    name=${2:?capture name}; shift 2
    [ "${1:-}" = "--" ] && shift
    capture_abi=${NV_CAPTURE_UVM_ABI:-}
    if [ -z "$capture_abi" ] && [ -r /sys/module/nvidia_rs/parameters/rm_api ]; then
        capture_abi=$(cat /sys/module/nvidia_rs/parameters/rm_api) || exit 2
    fi
    capture_abi=${capture_abi:-620}
    case "$capture_abi" in
        580|620) ;;
        *) echo "NV_CAPTURE_UVM_ABI must be 580 or 620" >&2; exit 2 ;;
    esac
    gcc -shared -fPIC -O1 -pthread -o "$SHIM_DIR/nv_ioctl_capture.so" tools/ioctl_capture/nv_ioctl_capture.c -ldl || exit 2
    out=captures/$name.jsonl
    : > "$out" || exit 2
    set -- timeout -k 5 30 "$@"
    if [ -n "${NV_CAPTURE_LIBRARY_PATH:-}" ]; then
        set -- "LD_LIBRARY_PATH=$NV_CAPTURE_LIBRARY_PATH" "$@"
    fi
    # CAPTURE_SUDO=sudo is needed against nvidia_rs when dev mode makes the nodes root-only.
    ${CAPTURE_SUDO:-} env NV_CAPTURE_OUT="$(pwd)/$out" NV_CAPTURE_UVM_ABI="$capture_abi" \
        LD_PRELOAD="$(pwd)/$SHIM_DIR/nv_ioctl_capture.so" "$@" \
        > "captures/$name.stdout" 2> "captures/$name.stderr"
    result=$?
    echo "exit=$result records=$(wc -l < "$out")"
    exit "$result"
    ;;
restore)
    capture_target || exit "$?"
    shift
    if [ -e /sys/module/nvidia_rs/initstate ]; then
        state=$(cat /sys/module/nvidia_rs/initstate) || exit 1
        if [ "$state" != live ]; then
            echo "refusing restore while nvidia_rs is $state" >&2
            exit 1
        fi
    fi
    restore_preflight || exit "$?"
    sync; sudo sh -c 'echo 3 > /proc/sys/vm/drop_caches; echo 1 > /proc/sys/vm/compact_memory'
    for m in nvidia_uvm nvidia; do
        [ -e "/sys/module/$m" ] || continue
        bounded 120 sudo rmmod "$m" || exit 1
    done
    # nvidia-modprobe made real nodes (major != nvidia_rs's misc 10) that would shadow our symlinks.
    sudo rm -f /dev/nvidia-uvm /dev/nvidia-uvm-tools /dev/nvidia0 /dev/nvidiactl
    sh tools/dev_reload.sh rm_api=620 gsp_abi=620 "$@" || exit "$?"
    sudo udevadm trigger --action=add --subsystem-match=misc
    ;;
*)
    echo "usage: $0 swap | run NAME -- CMD... | restore"; exit 2 ;;
esac
