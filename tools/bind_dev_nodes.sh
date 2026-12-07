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
    echo "       $0 --reconcile-caps|--unbind-caps"
    echo "       $0 --restore-caps MINOR..."
    echo "       $0 -h|--help"
    echo "Default: --bind. ALIAS is nvidiactl, nvidia-uvm, nvidia-modeset or nvidiaN."
    echo "--unbind-caps prints removed minors; --restore-caps accepts 1, 2 and 4323."
}

MODE="${1---bind}"
CAPS_TO_RESTORE=()
case "$MODE" in
    --bind|--unbind) [ "$#" -eq 0 ] || shift ;;
    --reconcile-caps|--unbind-caps)
        [ "$#" -eq 1 ] || { usage >&2; exit 2; }
        shift
        ;;
    --restore-caps)
        [ "$#" -ge 2 ] || { usage >&2; exit 2; }
        shift
        declare -A CAPS_SELECTED=()
        for minor in "$@"; do
            case "$minor" in 1|2|4323) ;; *) usage >&2; exit 2 ;; esac
            [ -z "${CAPS_SELECTED[$minor]:-}" ] || { usage >&2; exit 2; }
            CAPS_SELECTED["$minor"]=1
            CAPS_TO_RESTORE+=("$minor")
        done
        set --
        ;;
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
    if [ ! -c "$src" ]; then
        [ "$SELECTIVE" -eq 0 ] && return 0
        echo "ABORT: requested alias source $src is unavailable." >&2
        return 1
    fi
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

check_binding_environment() {
    local module state stock_uvm
    # Module registrations can still change while init or exit is running.
    for module in nvidia nvidia_uvm; do
        if [ -d "/sys/module/$module" ] || [ -L "/sys/module/$module" ]; then
            if ! state=$(cat "/sys/module/$module/initstate") || [ "$state" != live ]; then
                echo "ABORT: $module is not live; refusing to overwrite /dev/nvidia*." >&2
                return 1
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
            return 1
        fi
    fi
    if [ -d /sys/bus/pci/drivers/nvidia ] || [ -d /sys/module/nvidia_drm ] || [ "$stock_uvm" = 1 ]; then
        echo "ABORT: stock NVIDIA PCI, DRM or UVM driver is active; refusing to overwrite /dev/nvidia*." >&2
        return 1
    fi
    if [ "$MODE" = --bind ] && [ "$SELECTIVE" -eq 0 ] && [ ! -c /dev/nvidia-rs-rmapi-ctl ]; then
        echo "ABORT: /dev/nvidia-rs-rmapi-ctl not found (is nvidia_rs loaded?)." >&2
        return 1
    fi
}

alias_source() {
    case "$1" in
        nvidiactl) printf '%s\n' /dev/nvidia-rs-rmapi-ctl ;;
        nvidia-uvm) printf '%s\n' /dev/nvidia-rs-uvm ;;
        nvidia-modeset) printf '%s\n' /dev/nvidia-rs-modeset ;;
        nvidia[0-9]*) printf '/dev/nvidia-rs-rmapi-gpu%s\n' "${1#nvidia}" ;;
        *) return 2 ;;
    esac
}

validate_selected_sources() {
    local alias src
    for alias in "${!SELECTED[@]}"; do
        if [ "$alias" = nvidia-modeset ] && [ -d /sys/module/nvidia_modeset ]; then
            echo "ABORT: stock nvidia_modeset prevents restoring $alias." >&2
            return 1
        fi
        src=$(alias_source "$alias") || return 1
        if [ ! -c "$src" ]; then
            echo "ABORT: requested alias source $src is unavailable." >&2
            return 1
        fi
    done
}

read_native_registration() {
    local rc
    NATIVE_CTL=0
    NATIVE_GPU=0
    if grep -qE '^\s*195\s+(nvidia-ctl|nvidiactl)$' /proc/devices 2>/dev/null; then
        NATIVE_CTL=1
    else
        rc=$?
        [ "$rc" -eq 1 ] || { echo "ABORT: cannot read native device registration." >&2; return 1; }
    fi
    if [ "$NATIVE_CTL" -eq 1 ]; then
        if grep -qE '^\s*195\s+(nvidia-gpu|nvidia)$' /proc/devices 2>/dev/null; then
            NATIVE_GPU=1
        else
            rc=$?
            [ "$rc" -eq 1 ] || { echo "ABORT: cannot read native device registration." >&2; return 1; }
        fi
    fi
}

verify_selected_aliases() {
    local alias src dst expected actual
    validate_selected_sources || return 1
    for alias in "${!SELECTED[@]}"; do
        src=$(alias_source "$alias") || return 1
        dst="/dev/$alias"
        if [ -L "$dst" ] || [ ! -c "$dst" ]; then
            echo "ABORT: requested alias $dst was not restored." >&2
            return 1
        fi
        if [ "$alias" = nvidiactl ] && [ "$NATIVE_CTL" -eq 1 ]; then
            expected=c3:ff
        elif [[ "$alias" =~ ^nvidia[0-9]+$ ]] && [ "$NATIVE_GPU" -eq 1 ]; then
            expected=$(printf 'c3:%x' "${alias#nvidia}")
        else
            if ! is_mounted "$dst"; then
                echo "ABORT: requested alias $dst is not mounted." >&2
                return 1
            fi
            expected=$(stat -Lc '%t:%T' "$src") || return 1
        fi
        actual=$(stat -Lc '%t:%T' "$dst") || return 1
        if [ "$actual" != "$expected" ]; then
            echo "ABORT: requested alias $dst has device $actual, expected $expected." >&2
            return 1
        fi
    done
}

read_caps_major() {
    local caps_major normalized_major
    if ! caps_major=$(awk '/^Character devices:/{c=1;next} /^Block devices:/{c=0} c && $2 == "nvidia-caps" { print $1 }' /proc/devices); then
        echo "ABORT: cannot read capability-device registration." >&2
        return 1
    fi
    if [ -n "$caps_major" ] && [[ ! "$caps_major" =~ ^[1-9][0-9]*$ ]]; then
        echo "ABORT: invalid capability-device registration." >&2
        return 1
    fi
    if [ -n "$caps_major" ]; then
        normalized_major=$(printf '%u' "$caps_major" 2>/dev/null) || return 1
        if [ "$normalized_major" != "$caps_major" ]; then
            echo "ABORT: invalid capability-device major." >&2
            return 1
        fi
    fi
    printf '%s\n' "$caps_major"
}

unbind_caps() {
    local caps_dir=/dev/nvidia-caps caps_major minor cap_node want_dev current_dev
    local -a owned_minors=()
    caps_major=$(read_caps_major) || return 1
    # Once the registration is gone, filenames cannot establish ownership.
    [ -n "$caps_major" ] || return 0
    if [ -L "$caps_dir" ] || { [ -e "$caps_dir" ] && [ ! -d "$caps_dir" ]; }; then
        echo "ABORT: $caps_dir must be a real directory." >&2
        return 1
    fi
    [ -d "$caps_dir" ] || return 0
    # Check every owned node before removing any. A known filename alone does
    # not authorize deleting a link, a different device, or another file type.
    for minor in 1 2 4323; do
        cap_node="$caps_dir/nvidia-cap${minor}"
        [ ! -L "$cap_node" ] && [ -c "$cap_node" ] || continue
        current_dev=$(stat -Lc '%t:%T' "$cap_node") || return 1
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        [ "$current_dev" = "$want_dev" ] || continue
        if is_mounted "$cap_node"; then
            echo "ABORT: capability node $cap_node is mounted." >&2
            return 1
        else
            [ "$?" -eq 1 ] || return 1
        fi
        owned_minors+=("$minor")
    done
    for minor in "${owned_minors[@]}"; do
        if [ -L "$caps_dir" ] || [ ! -d "$caps_dir" ]; then
            echo "ABORT: $caps_dir changed during capability-node removal." >&2
            return 1
        fi
        cap_node="$caps_dir/nvidia-cap${minor}"
        # Emit each completed removal immediately, including on partial failure.
        # Without -f, an already-absent path cannot produce a false receipt.
        rm -- "$cap_node" <&- || return 1
        printf '%s\n' "$minor"
    done
}

restore_caps() {
    local caps_dir=/dev/nvidia-caps caps_major minor cap_node want_dev current_dev
    local restore_status=0
    caps_major=$(read_caps_major) || return 1
    if [ -z "$caps_major" ]; then
        echo "ABORT: cannot restore capability nodes without a current registration." >&2
        return 1
    fi
    for minor in "$@"; do
        if [ -L "$caps_dir" ] || [ ! -d "$caps_dir" ]; then
            echo "ABORT: $caps_dir must be a real directory for capability-node restoration." >&2
            return 1
        fi
        cap_node="$caps_dir/nvidia-cap${minor}"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        if [ -e "$cap_node" ] || [ -L "$cap_node" ]; then
            if [ -c "$cap_node" ]; then
                if ! current_dev=$(stat -Lc '%t:%T' "$cap_node"); then
                    echo "ABORT: cannot inspect existing capability node $cap_node." >&2
                    restore_status=1
                    continue
                fi
                [ "$current_dev" != "$want_dev" ] || continue
            fi
            echo "ABORT: refusing to replace existing capability node $cap_node during restoration." >&2
            restore_status=1
            continue
        fi
        # mknod fails if another owner creates the path; never remove or replace it.
        mknod -m 444 -- "$cap_node" c "$caps_major" "$minor" || restore_status=1
    done
    return "$restore_status"
}

reconcile_caps() {
    local caps_dir=/dev/nvidia-caps caps_major minor cap_node want_dev
    local check_only=${1:-} linked_directory=0
    local -A current_devices=()
    caps_major=$(read_caps_major) || return 1
    # Cleanup needs the old registration and belongs before module teardown.
    [ -n "$caps_major" ] || return 0
    if [ -L "$caps_dir" ]; then
        linked_directory=1
        if [ ! -d "$caps_dir" ]; then
            echo "ABORT: $caps_dir does not resolve to a directory." >&2
            return 1
        fi
    elif [ -e "$caps_dir" ] && [ ! -d "$caps_dir" ]; then
        echo "ABORT: $caps_dir must be a directory." >&2
        return 1
    fi
    # Check the complete managed set before replacing any node.
    for minor in 1 2 4323; do
        cap_node="$caps_dir/nvidia-cap${minor}"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        if [ -c "$cap_node" ]; then
            current_devices["$minor"]=$(stat -Lc '%t:%T' "$cap_node") || return 1
        fi
        # An already-correct link or mount needs no mutation or ownership
        # claim. This also permits a correctly populated linked directory.
        [ "${current_devices[$minor]:-}" != "$want_dev" ] || continue
        if [ "$linked_directory" -eq 1 ]; then
            echo "ABORT: $cap_node needs repair through a linked directory." >&2
            return 1
        fi
        if [ ! -L "$cap_node" ] && [ -d "$cap_node" ]; then
            echo "ABORT: capability node $cap_node is a directory." >&2
            return 1
        fi
        if is_mounted "$cap_node"; then
            echo "ABORT: capability node $cap_node is mounted." >&2
            return 1
        else
            [ "$?" -eq 1 ] || return 1
        fi
    done
    [ "$check_only" != --check-only ] || return 0
    [ "$linked_directory" -eq 0 ] || return 0
    if [ ! -d "$caps_dir" ]; then
        mkdir -p -m 755 -- "$caps_dir" || return 1
    fi
    for minor in 1 2 4323; do
        cap_node="$caps_dir/nvidia-cap${minor}"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        [ "${current_devices[$minor]:-}" != "$want_dev" ] || continue
        if [ -L "$caps_dir" ] || [ ! -d "$caps_dir" ]; then
            echo "ABORT: $caps_dir changed during capability-node repair." >&2
            return 1
        fi
        if [ -e "$cap_node" ] || [ -L "$cap_node" ]; then
            rm -f -- "$cap_node" || return 1
        fi
        if [ -L "$caps_dir" ] || [ ! -d "$caps_dir" ]; then
            echo "ABORT: $caps_dir changed during capability-node repair." >&2
            return 1
        fi
        mknod -m 444 -- "$cap_node" c "$caps_major" "$minor" || return 1
    done
}

case "$MODE" in
    --bind)
        check_binding_environment || exit 1
        if [ "$SELECTIVE" -eq 1 ]; then
            validate_selected_sources || exit 1
        else
            # Reject an unsafe caps layout before changing standard aliases.
            # The final reconciliation rereads registration and layout.
            reconcile_caps --check-only || exit 1
        fi
        read_native_registration || exit 1
        # When nvidia_rs registered major 195 directly (stock nvidia.ko unloaded),
        # /dev/nvidiactl (195:255) and /dev/nvidia0 (195:0) already route to nvidia_rs;
        # do not shadow them with misc (major 10) nodes because libnvidia-ml checks major==195.
        if selected nvidiactl; then
            if [ "$NATIVE_CTL" -eq 1 ]; then
                if [ -L /dev/nvidiactl ] || [ ! -c /dev/nvidiactl ] || [ "$(stat -Lc '%t:%T' /dev/nvidiactl 2>/dev/null || true)" != "c3:ff" ]; then
                    unmount_if_mounted /dev/nvidiactl
                    rm -f /dev/nvidiactl
                    mknod -m 666 /dev/nvidiactl c 195 255
                fi
            else
                bind_one /dev/nvidia-rs-rmapi-ctl /dev/nvidiactl
            fi
        fi
        if [ "$NATIVE_GPU" -eq 1 ]; then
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
        if [ "$SELECTIVE" -eq 1 ]; then
            verify_selected_aliases || exit 1
        else
            reconcile_caps || exit 1
        fi
        ;;
    --reconcile-caps)
        check_binding_environment || exit 1
        reconcile_caps || exit 1
        ;;
    --unbind-caps)
        check_binding_environment || exit 1
        unbind_caps || exit 1
        ;;
    --restore-caps)
        check_binding_environment || exit 1
        restore_caps "${CAPS_TO_RESTORE[@]}" || exit 1
        ;;
    --unbind)
        for dst in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
            [ -e "$dst" ] || continue
            selected "${dst##*/}" || continue
            unbind_one "$dst"
        done
        if [ "$SELECTIVE" -eq 0 ] && [ ! -d /sys/module/nvidia ] && [ -d /dev/nvidia-caps ]; then
            check_binding_environment || exit 1
            unbind_caps >/dev/null || exit 1
        fi
        ;;
esac
