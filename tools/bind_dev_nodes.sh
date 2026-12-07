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
    echo "       $0 --restore-caps RECEIPT..."
    echo "       $0 --check-layout"
    echo "       $0 -h|--help"
    echo "Default: --bind. ALIAS is nvidiactl, nvidia-uvm, nvidia-modeset or nvidiaN."
    echo "Caps receipts: minor:mode:uid:gid:directory-device:directory-inode."
}


parse_caps_receipt() {
    local value normalized
    [[ "$1" =~ ^(1|2|4323):([0-7]{4}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,19}):([1-9][0-9]{0,19})$ ]] || return 1
    RECEIPT_MINOR="${BASH_REMATCH[1]}"
    RECEIPT_MODE="${BASH_REMATCH[2]}"
    RECEIPT_UID="${BASH_REMATCH[3]}"
    RECEIPT_GID="${BASH_REMATCH[4]}"
    RECEIPT_DIR_DEV="${BASH_REMATCH[5]}"
    RECEIPT_DIR_INO="${BASH_REMATCH[6]}"
    [ "$RECEIPT_UID" -le 4294967294 ] && [ "$RECEIPT_GID" -le 4294967294 ] || return 1
    for value in "$RECEIPT_DIR_DEV" "$RECEIPT_DIR_INO"; do
        normalized=$(printf '%u' "$value" 2>/dev/null) || return 1
        [ "$normalized" = "$value" ] || return 1
    done
}

MODE="${1---bind}"
CAPS_TO_RESTORE=()
case "$MODE" in
    --bind|--unbind) [ "$#" -eq 0 ] || shift ;;
    --reconcile-caps|--unbind-caps|--check-layout)
        [ "$#" -eq 1 ] || { usage >&2; exit 2; }
        shift
        ;;
    --restore-caps)
        [ "$#" -ge 2 ] || { usage >&2; exit 2; }
        shift
        declare -A CAPS_SELECTED=()
        CAPS_RECEIPT_DIR=""
        for receipt in "$@"; do
            parse_caps_receipt "$receipt" || { usage >&2; exit 2; }
            [ -z "${CAPS_SELECTED[$RECEIPT_MINOR]:-}" ] || { usage >&2; exit 2; }
            receipt_dir="$RECEIPT_DIR_DEV:$RECEIPT_DIR_INO"
            [ -z "$CAPS_RECEIPT_DIR" ] || [ "$CAPS_RECEIPT_DIR" = "$receipt_dir" ] || { usage >&2; exit 2; }
            CAPS_RECEIPT_DIR="$receipt_dir"
            CAPS_SELECTED["$RECEIPT_MINOR"]=1
            CAPS_TO_RESTORE+=("$receipt")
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
    src_dev=$(stat -Lc '%t:%T:%d:%i' "$src")
    if is_mounted "$dst"; then
        local dst_dev
        dst_dev=$(stat -Lc '%t:%T:%d:%i' "$dst" 2>/dev/null || true)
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
    local alias src dst expected actual device_format
    validate_selected_sources || return 1
    for alias in "${!SELECTED[@]}"; do
        src=$(alias_source "$alias") || return 1
        dst="/dev/$alias"
        device_format='%t:%T'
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
            device_format='%t:%T:%d:%i'
            expected=$(stat -Lc "$device_format" "$src") || return 1
        fi
        actual=$(stat -Lc "$device_format" "$dst") || return 1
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

caps_policy_mode() {
    case "$1" in
        1|4323) printf '%s\n' 0400 ;;
        2) printf '%s\n' 0444 ;;
        *) return 1 ;;
    esac
}

# Caps operations run in subshells. Relative node paths below stay in the
# observed directory even if its public name is replaced during inspection.
pin_caps_directory() {
    local allow_link="$2" observed
    CAPS_DIR_PATH="$1"
    if { [ "$allow_link" -eq 0 ] && [ -L "$CAPS_DIR_PATH" ]; } || [ ! -d "$CAPS_DIR_PATH" ]; then
        echo "ABORT: $CAPS_DIR_PATH must be a real directory for this operation." >&2
        return 1
    fi
    CAPS_DIR_ID=$(stat -Lc '%d:%i' -- "$CAPS_DIR_PATH") || return 1
    cd -P -- "$CAPS_DIR_PATH" || return 1
    observed=$(stat -Lc '%d:%i' -- .) || return 1
    if [ "$observed" != "$CAPS_DIR_ID" ]; then
        echo "ABORT: capability directory changed while opening it." >&2
        return 1
    fi
    caps_directory_unchanged "$allow_link"
}

caps_directory_unchanged() {
    local observed
    if { [ "$1" -eq 0 ] && [ -L "$CAPS_DIR_PATH" ]; } || [ ! -d "$CAPS_DIR_PATH" ]; then
        echo "ABORT: capability directory layout changed." >&2
        return 1
    fi
    observed=$(stat -Lc '%d:%i' -- "$CAPS_DIR_PATH") || return 1
    if [ "$observed" != "$CAPS_DIR_ID" ]; then
        echo "ABORT: capability directory identity changed." >&2
        return 1
    fi
}

read_caps_node_metadata() {
    local metadata raw_mode
    metadata=$(stat -Lc '%t:%T:%a:%u:%g' -- "$1") || return 1
    if [[ ! "$metadata" =~ ^([0-9a-f]+:[0-9a-f]+):([0-7]{1,4}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,9})$ ]]; then
        echo "ABORT: invalid capability-node metadata for $1." >&2
        return 1
    fi
    CAP_NODE_DEV="${BASH_REMATCH[1]}"
    raw_mode="${BASH_REMATCH[2]}"
    CAP_NODE_UID="${BASH_REMATCH[3]}"
    CAP_NODE_GID="${BASH_REMATCH[4]}"
    CAP_NODE_MODE=$(printf '%04o' "$((8#$raw_mode))") || return 1
    [ "$CAP_NODE_UID" -le 4294967294 ] && [ "$CAP_NODE_GID" -le 4294967294 ] || return 1
}

caps_node_not_mounted() {
    if is_mounted "$1"; then
        echo "ABORT: capability node $1 is mounted." >&2
        return 1
    else
        [ "$?" -eq 1 ] || return 1
    fi
}

# Build in a private directory at mode 0000, then publish without replacing a
# concurrent owner's path. Failed ownership/mode setup never exposes the node.
create_caps_node() (
    local minor="$1" major="$2" mode="$3" owner_uid="$4" owner_gid="$5"
    local stage cap_node="./nvidia-cap$1" expected
    caps_directory_unchanged 0 || return 1
    stage=$(mktemp -d -- .nvdriver-caps.XXXXXXXX) || return 1
    trap 'rm -f -- "$stage/node"; rmdir -- "$stage"' EXIT
    chmod 700 -- "$stage" || return 1
    mknod -m 0000 -- "$stage/node" c "$major" "$minor" || return 1
    chown --no-dereference -- "$owner_uid:$owner_gid" "$stage/node" || return 1
    chmod "$mode" -- "$stage/node" || return 1
    read_caps_node_metadata "$stage/node" || return 1
    expected=$(printf '%x:%x' "$major" "$minor") || return 1
    if [ "$CAP_NODE_DEV" != "$expected" ] || [ "$CAP_NODE_MODE" != "$mode" ] ||
       [ "$CAP_NODE_UID" != "$owner_uid" ] || [ "$CAP_NODE_GID" != "$owner_gid" ]; then
        echo "ABORT: staged capability node does not match its required metadata." >&2
        return 1
    fi
    caps_directory_unchanged 0 || return 1
    ln -T -- "$stage/node" "$cap_node" || return 1
)

unbind_caps() (
    local caps_dir=/dev/nvidia-caps caps_major live_major minor cap_node want_dev receipt
    local -a owned_minors=()
    caps_major=$(read_caps_major) || return 1
    # Once registration is gone, filenames cannot establish ownership.
    [ -n "$caps_major" ] || return 0
    if [ ! -e "$caps_dir" ] && [ ! -L "$caps_dir" ]; then return 0; fi
    pin_caps_directory "$caps_dir" 0 || return 1
    # Validate the whole owned set before deleting any member.
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        [ -c "$cap_node" ] || continue
        read_caps_node_metadata "$cap_node" || return 1
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        [ "$CAP_NODE_DEV" = "$want_dev" ] || continue
        if [ -L "$cap_node" ]; then
            echo "ABORT: matching capability link $caps_dir/nvidia-cap$minor cannot be retired safely." >&2
            return 1
        fi
        caps_node_not_mounted "$cap_node" || return 1
        receipt="$minor:$CAP_NODE_MODE:$CAP_NODE_UID:$CAP_NODE_GID:$CAPS_DIR_ID"
        parse_caps_receipt "$receipt" || return 1
        owned_minors+=("$minor")
    done
    for minor in "${owned_minors[@]}"; do
        cap_node="./nvidia-cap$minor"
        caps_directory_unchanged 0 || return 1
        live_major=$(read_caps_major) || return 1
        if [ "$live_major" != "$caps_major" ] || [ -L "$cap_node" ] || [ ! -c "$cap_node" ]; then
            echo "ABORT: capability registration or node changed before removal of $cap_node." >&2
            return 1
        fi
        read_caps_node_metadata "$cap_node" || return 1
        want_dev=$(printf '%x:%x' "$live_major" "$minor") || return 1
        if [ "$CAP_NODE_DEV" != "$want_dev" ]; then
            echo "ABORT: capability device identity changed before removal of $cap_node." >&2
            return 1
        fi
        caps_node_not_mounted "$cap_node" || return 1
        receipt="$minor:$CAP_NODE_MODE:$CAP_NODE_UID:$CAP_NODE_GID:$CAPS_DIR_ID"
        parse_caps_receipt "$receipt" || return 1
        caps_directory_unchanged 0 || return 1
        # Rechecks bound races; they do not make unlink atomic with inspection.
        rm -- "$cap_node" <&- || return 1
        printf '%s\n' "$receipt"
    done
)

restore_caps() (
    local caps_dir=/dev/nvidia-caps caps_major receipt minor cap_node want_dev
    local original_mode owner_uid owner_gid expected_dir policy_mode allowed_mode
    local restore_status=0
    caps_major=$(read_caps_major) || return 1
    if [ -z "$caps_major" ]; then
        echo "ABORT: cannot restore capability nodes without a current registration." >&2
        return 1
    fi
    pin_caps_directory "$caps_dir" 0 || return 1
    if [ "$CAPS_DIR_ID" != "$CAPS_RECEIPT_DIR" ]; then
        echo "ABORT: refusing to restore into a replacement capability directory." >&2
        return 1
    fi
    for receipt in "$@"; do
        parse_caps_receipt "$receipt" || return 1
        minor="$RECEIPT_MINOR"
        original_mode="$RECEIPT_MODE"
        owner_uid="$RECEIPT_UID"
        owner_gid="$RECEIPT_GID"
        expected_dir="$RECEIPT_DIR_DEV:$RECEIPT_DIR_INO"
        [ "$CAPS_DIR_ID" = "$expected_dir" ] || return 1
        caps_directory_unchanged 0 || return 1
        policy_mode=$(caps_policy_mode "$minor") || return 1
        allowed_mode=$(printf '%04o' "$((8#$original_mode & 8#$policy_mode))") || return 1
        cap_node="./nvidia-cap$minor"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        if [ -e "$cap_node" ] || [ -L "$cap_node" ]; then
            if [ -c "$cap_node" ]; then
                if ! read_caps_node_metadata "$cap_node"; then
                    restore_status=1
                    continue
                fi
                if [ "$CAP_NODE_DEV" = "$want_dev" ] && [ "$CAP_NODE_UID" = "$owner_uid" ] &&
                   [ "$CAP_NODE_GID" = "$owner_gid" ] &&
                   [ "$((8#$CAP_NODE_MODE & ~8#$allowed_mode))" -eq 0 ]; then
                    continue
                fi
            fi
            echo "ABORT: existing capability node $cap_node conflicts with its removal receipt." >&2
            restore_status=1
            continue
        fi
        create_caps_node "$minor" "$caps_major" "$allowed_mode" "$owner_uid" "$owner_gid" || restore_status=1
    done
    caps_directory_unchanged 0 || restore_status=1
    return "$restore_status"
)

reconcile_caps() (
    local caps_dir=/dev/nvidia-caps caps_major minor cap_node want_dev policy_mode
    local check_only=${1:-} linked_directory=0
    local -A current_devices=()
    caps_major=$(read_caps_major) || return 1
    [ -n "$caps_major" ] || return 0
    if [ -L "$caps_dir" ]; then
        linked_directory=1
    elif [ ! -e "$caps_dir" ]; then
        [ "$check_only" != --check-only ] || return 0
        mkdir -p -m 755 -- "$caps_dir" || return 1
    fi
    pin_caps_directory "$caps_dir" 1 || return 1
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        if [ -c "$cap_node" ]; then
            current_devices["$minor"]=$(stat -Lc '%t:%T' -- "$cap_node") || return 1
        fi
        # Correct links/mounts are read-only uses, not ownership claims.
        [ "${current_devices[$minor]:-}" != "$want_dev" ] || continue
        if [ "$linked_directory" -eq 1 ]; then
            echo "ABORT: $caps_dir/nvidia-cap$minor needs repair through a linked directory." >&2
            return 1
        fi
        if [ ! -L "$cap_node" ] && [ -d "$cap_node" ]; then
            echo "ABORT: capability node $cap_node is a directory." >&2
            return 1
        fi
        caps_node_not_mounted "$cap_node" || return 1
    done
    caps_directory_unchanged 1 || return 1
    [ "$check_only" != --check-only ] || return 0
    [ "$linked_directory" -eq 0 ] || return 0
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        [ "${current_devices[$minor]:-}" != "$want_dev" ] || continue
        caps_directory_unchanged 0 || return 1
        caps_node_not_mounted "$cap_node" || return 1
        if [ -e "$cap_node" ] || [ -L "$cap_node" ]; then
            rm -f -- "$cap_node" || return 1
        fi
        policy_mode=$(caps_policy_mode "$minor") || return 1
        create_caps_node "$minor" "$caps_major" "$policy_mode" 0 0 || return 1
    done
    caps_directory_unchanged 0
)

check_caps_layout() (
    local caps_dir=/dev/nvidia-caps minor cap_node
    if [ ! -e "$caps_dir" ] && [ ! -L "$caps_dir" ]; then return 0; fi
    if [ -L "$caps_dir" ]; then
        echo "ABORT: prepare a real $caps_dir directory before installing, or set BIND_DEV_NODES=0." >&2
        return 1
    fi
    pin_caps_directory "$caps_dir" 0 || return 1
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        if { [ ! -L "$cap_node" ] && [ -d "$cap_node" ]; } ||
           { [ -L "$cap_node" ] && [ -c "$cap_node" ]; }; then
            echo "ABORT: capability path $cap_node cannot be retired safely before installation." >&2
            return 1
        fi
        caps_node_not_mounted "$cap_node" || return 1
    done
    caps_directory_unchanged 0
)

report_remaining_caps() (
    local caps_dir=/dev/nvidia-caps minor cap_node remaining=0
    if [ ! -e "$caps_dir" ] && [ ! -L "$caps_dir" ]; then return 0; fi
    pin_caps_directory "$caps_dir" 1 || return 1
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        if [ -c "$cap_node" ] || [ -L "$cap_node" ]; then
            echo "ABORT: capability device path remains: $caps_dir/nvidia-cap$minor; ownership was not established." >&2
            remaining=1
        fi
    done
    caps_directory_unchanged 1 || remaining=1
    return "$remaining"
)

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
    --check-layout)
        check_caps_layout || exit 1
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
        if [ "$SELECTIVE" -eq 0 ] && { [ -e /dev/nvidia-caps ] || [ -L /dev/nvidia-caps ]; }; then
            caps_status=0
            if check_binding_environment; then
                unbind_caps >/dev/null || caps_status=1
            else
                caps_status=1
            fi
            report_remaining_caps || caps_status=1
            [ "$caps_status" -eq 0 ] || exit 1
        fi
        ;;
esac
