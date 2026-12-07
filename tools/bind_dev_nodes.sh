#!/usr/bin/env bash
# Bind-mount nvidia_rs device nodes onto standard /dev/nvidia* paths so
# unmodified CUDA/NVML userspace tools (nvidia-smi, btop, llama.cpp, PyTorch)
# work system-wide without a per-process mount namespace.
#
# Refuses to run while stock nvidia.ko is loaded (safe for Dual-GPU hosts).
set -euo pipefail

usage() {
    echo "Usage: $0 [--bind|--unbind]"
    echo "       $0 --bind|--unbind --only ALIAS..."
    echo "       $0 -h|--help"
    echo "Default: --bind. ALIAS is nvidiactl, nvidia-uvm, nvidia-modeset or nvidiaN."
}

MODE="${1---bind}"
case "$MODE" in
    --bind|--unbind) [ "$#" -eq 0 ] || shift ;;
    -h|--help)
        [ "$#" -eq 1 ] || { usage >&2; exit 2; }
        usage
        exit 0
        ;;
    *) usage >&2; exit 2 ;;
esac
SELECTIVE=0
declare -A SELECTED=()
if [ "$#" -ne 0 ]; then
    [ "$1" = --only ] && [ "$#" -ge 2 ] || { usage >&2; exit 2; }
    SELECTIVE=1
    shift
    for alias in "$@"; do
        if [[ ! "$alias" =~ ^nvidia(ctl|-uvm|-modeset|0|[1-9][0-9]{0,9})$ ]] ||
           [[ -n "${SELECTED[$alias]:-}" ]]; then
            usage >&2
            exit 2
        fi
        SELECTED["$alias"]=1
    done
fi

selected() {
    [ "$SELECTIVE" -eq 0 ] || [ -n "${SELECTED[$1]:-}" ]
}

is_mounted() {
    [ -e "$1" ] || [ -L "$1" ] || return 1
    local rc
    if mountpoint --nofollow -q -- "$1" 2>/dev/null; then
        return 0
    else
        rc=$?
    fi
    [ "$rc" -eq 32 ] && return 1
    echo "ABORT: cannot inspect mount state of $1 (exit $rc)." >&2
    return 2
}

unmount_if_mounted() {
    if is_mounted "$1"; then
        umount "$1"
    else
        [ "$?" -eq 1 ]
    fi
}

bind_one() {
    local src="$1"
    local dst="$2"
    [ -c "$src" ] || return 0
    local src_dev
    src_dev=$(stat -Lc '%t:%T' "$src")
    if is_mounted "$dst"; then
        local dst_dev
        dst_dev=$(stat -Lc '%t:%T' "$dst" 2>/dev/null || true)
        if [ "$dst_dev" = "$src_dev" ]; then
            return 0
        fi
        umount "$dst"
    else
        [ "$?" -eq 1 ] || return 2
    fi
    if [ -L "$dst" ]; then
        # CDI discovery requires a real bind mount for a selected alias.
        rm -f "$dst"
    fi
    local created_stub=0
    if [ ! -e "$dst" ]; then
        touch "$dst"
        created_stub=1
    fi
    if ! mount --bind "$src" "$dst"; then
        if [ "$created_stub" -eq 1 ]; then
            rm -f "$dst"
        fi
        return 1
    fi
}

unbind_one() {
    local dst="$1"
    unmount_if_mounted "$dst"
    # Clean up empty regular-file stub created by bind_one even if already unmounted
    # (never delete real char device nodes, symlinks, or non-empty files).
    if [ ! -L "$dst" ] && [ -f "$dst" ] && [ ! -s "$dst" ]; then
        rm -f "$dst"
    fi
}

case "$MODE" in
    --bind)
        # Module registrations can still change while init or exit is running.
        for module in nvidia nvidia_uvm; do
            if [ -d "/sys/module/$module" ] || [ -L "/sys/module/$module" ]; then
                if ! state=$(cat "/sys/module/$module/initstate") || [ "$state" != live ]; then
                    echo "ABORT: $module is not live; refusing to overwrite /dev/nvidia*." >&2
                    exit 1
                fi
            fi
        done
        # Presence markers own no devices; a loaded stock UVM module does.
        stock_uvm=0
        if [ -d /sys/module/nvidia_uvm ]; then
            if ! stock_uvm=$(awk '
                /^Character devices:/ { character=1; next }
                /^Block devices:/ { character=0 }
                character && $2 == "nvidia-uvm" { found=1 }
                END { print found ? 1 : 0 }
            ' /proc/devices); then
                echo "ABORT: cannot read /proc/devices; refusing to overwrite /dev/nvidia*." >&2
                exit 1
            fi
        fi
        if [ -d /sys/bus/pci/drivers/nvidia ] || [ -d /sys/module/nvidia_drm ] || [ "$stock_uvm" = 1 ]; then
            echo "ABORT: stock NVIDIA PCI, DRM or UVM driver is active; refusing to overwrite /dev/nvidia*." >&2
            exit 1
        fi
        if [ ! -c /dev/nvidia-rs-rmapi-ctl ]; then
            echo "ABORT: /dev/nvidia-rs-rmapi-ctl not found (is nvidia_rs loaded?)." >&2
            exit 1
        fi
        # When nvidia_rs registered major 195 directly (stock nvidia.ko unloaded),
        # /dev/nvidiactl (195:255) and /dev/nvidia0 (195:0) already route to nvidia_rs;
        # do not shadow them with misc (major 10) nodes because libnvidia-ml checks major==195.
        if selected nvidiactl; then
            if grep -qE '^\s*195\s+(nvidia-ctl|nvidiactl)$' /proc/devices 2>/dev/null; then
                if [ -L /dev/nvidiactl ] || [ ! -c /dev/nvidiactl ] || [ "$(stat -Lc '%t:%T' /dev/nvidiactl 2>/dev/null || true)" != "c3:ff" ]; then
                    unmount_if_mounted /dev/nvidiactl
                    rm -f /dev/nvidiactl
                    mknod -m 666 /dev/nvidiactl c 195 255
                fi
            else
                bind_one /dev/nvidia-rs-rmapi-ctl /dev/nvidiactl
            fi
        fi
        if grep -qE '^\s*195\s+(nvidia-ctl|nvidiactl)$' /proc/devices 2>/dev/null &&
           grep -qE '^\s*195\s+(nvidia-gpu|nvidia)$' /proc/devices 2>/dev/null; then
            for src in /dev/nvidia-rs-rmapi-gpu[0-9]*; do
                [ -c "$src" ] || continue
                idx="${src#/dev/nvidia-rs-rmapi-gpu}"
                selected "nvidia${idx}" || continue
                hex_idx=$(printf '%x' "$idx")
                dst="/dev/nvidia${idx}"
                if [ -L "$dst" ] || [ ! -c "$dst" ] || [ "$(stat -Lc '%t:%T' "$dst" 2>/dev/null || true)" != "c3:${hex_idx}" ]; then
                    unmount_if_mounted "$dst"
                    rm -f "$dst"
                    mknod -m 666 "$dst" c 195 "$idx"
                fi
            done
        else
            for src in /dev/nvidia-rs-rmapi-gpu[0-9]*; do
                [ -c "$src" ] || continue
                idx="${src#/dev/nvidia-rs-rmapi-gpu}"
                selected "nvidia${idx}" || continue
                bind_one "$src" "/dev/nvidia${idx}"
            done
        fi
        if selected nvidia-uvm; then
            bind_one /dev/nvidia-rs-uvm /dev/nvidia-uvm
        fi
        if selected nvidia-modeset && [ -c /dev/nvidia-rs-modeset ] && [ ! -d /sys/module/nvidia_modeset ]; then
            bind_one /dev/nvidia-rs-modeset /dev/nvidia-modeset
        fi
        if [ "$SELECTIVE" -eq 0 ]; then
            caps_major=$(awk '/^Character devices:/{c=1;next} /^Block devices:/{c=0} c && $2 == "nvidia-caps" { print $1; exit }' /proc/devices 2>/dev/null || true)
            if [ -n "$caps_major" ]; then
                mkdir -p -m 755 /dev/nvidia-caps
                for minor in 1 2 4323; do
                    cap_node="/dev/nvidia-caps/nvidia-cap${minor}"
                    if [ -L "$cap_node" ] || { [ -e "$cap_node" ] && [ ! -c "$cap_node" ]; }; then
                        rm -f "$cap_node"
                    fi
                    if [ -c "$cap_node" ]; then
                        cur_dev=$(stat -Lc '%t:%T' "$cap_node" 2>/dev/null || true)
                        want_dev=$(printf '%x:%x' "$caps_major" "$minor")
                        if [ "$cur_dev" != "$want_dev" ]; then
                            rm -f "$cap_node"
                        fi
                    fi
                    if [ ! -c "$cap_node" ]; then
                        mknod -m 444 "$cap_node" c "$caps_major" "$minor"
                    fi
                done
            fi
        fi
        ;;
    --unbind)
        for dst in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
            [ -e "$dst" ] || continue
            selected "${dst##*/}" || continue
            unbind_one "$dst"
        done
        if [ "$SELECTIVE" -eq 0 ] && [ ! -d /sys/module/nvidia ] && [ -d /dev/nvidia-caps ]; then
            for cap_node in /dev/nvidia-caps/nvidia-cap1 /dev/nvidia-caps/nvidia-cap2 /dev/nvidia-caps/nvidia-cap4323; do
                [ -c "$cap_node" ] && rm -f "$cap_node"
            done
            rmdir /dev/nvidia-caps 2>/dev/null || true
        fi
        ;;
esac
