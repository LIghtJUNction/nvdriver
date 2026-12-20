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
    echo "       $0 --reconcile-caps [RECEIPT...]"
    echo "       $0 --reconcile-caps --only-removed [RECEIPT...]"
    echo "       $0 --unbind-caps [--expect-directory DEVICE:INODE]"
    echo "       $0 --restore-caps RECEIPT..."
    echo "       $0 --list-bound"
    echo "       $0 --check-layout"
    echo "       $0 --check-recovery"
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

valid_caps_directory_id() {
    local value normalized
    [[ "$1" =~ ^(0|[1-9][0-9]{0,19}):([1-9][0-9]{0,19})$ ]] || return 1
    for value in "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}"; do
        normalized=$(printf '%u' "$value" 2>/dev/null) || return 1
        [ "$normalized" = "$value" ] || return 1
    done
}

MODE="${1---bind}"
CAPS_TO_RESTORE=()
declare -A CAPS_SELECTED=()
CAPS_RECEIPT_DIR=""
CAPS_EXPECTED_DIR=""
CAPS_ONLY_REMOVED=0
case "$MODE" in
    --bind|--unbind) [ "$#" -eq 0 ] || shift ;;
    --unbind-caps)
        shift
        if [ "$#" -ne 0 ]; then
            [ "$#" -eq 2 ] && [ "$1" = --expect-directory ] &&
                valid_caps_directory_id "$2" || { usage >&2; exit 2; }
            CAPS_EXPECTED_DIR="$2"
            shift 2
        fi
        ;;
    --check-layout|--check-recovery|--list-bound)
        [ "$#" -eq 1 ] || { usage >&2; exit 2; }
        shift
        ;;
    --restore-caps|--reconcile-caps)
        [ "$MODE" = --reconcile-caps ] || [ "$#" -ge 2 ] || { usage >&2; exit 2; }
        shift
        if [ "$MODE" = --reconcile-caps ] && [ "${1:-}" = --only-removed ]; then
            CAPS_ONLY_REMOVED=1
            shift
        fi
        for receipt in "$@"; do
            parse_caps_receipt "$receipt" || { usage >&2; exit 2; }
            [ -z "${CAPS_SELECTED[$RECEIPT_MINOR]:-}" ] || { usage >&2; exit 2; }
            receipt_dir="$RECEIPT_DIR_DEV:$RECEIPT_DIR_INO"
            [ -z "$CAPS_RECEIPT_DIR" ] || [ "$CAPS_RECEIPT_DIR" = "$receipt_dir" ] || { usage >&2; exit 2; }
            CAPS_RECEIPT_DIR="$receipt_dir"
            CAPS_SELECTED["$RECEIPT_MINOR"]="$receipt"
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

ALIAS_FAILED=0
record_alias_failure() {
    [ "$SELECTIVE" -eq 1 ] || exit 1
    ALIAS_FAILED=1
}

# Default device operations must not race either reload transaction or discard
# its saved state. Recovery uses explicit aliases and removal receipts.
# Keep independent flock descriptions open until this process and its children
# exit; an inherited reload descriptor never grants a provisioning bypass.
PROVISION_LOCK_FDS=()
read_provision_directory() {
    local metadata
    if [ -L "$1" ] || [ ! -d "$1" ]; then
        echo "ABORT: recovery state directory must be a real root-owned 0700 directory: $1." >&2
        return 1
    fi
    metadata=$(stat -Lc '%u:%a:%d:%i' -- "$1") || return 1
    if [[ ! "$metadata" =~ ^0:700:([0-9]+):([1-9][0-9]*)$ ]]; then
        echo "ABORT: unsafe recovery state directory permissions: $1." >&2
        return 1
    fi
    PROVISION_DIR_ID="${BASH_REMATCH[1]}:${BASH_REMATCH[2]}"
}

read_provision_lock() {
    local metadata
    if [ -L "$1" ]; then
        echo "ABORT: recovery lock must not be a symbolic link: $1." >&2
        return 1
    fi
    if [ ! -f "$1" ]; then
        echo "ABORT: recovery lock must be a real regular file: $1." >&2
        return 1
    fi
    metadata=$(stat -Lc '%u:%a:%h:%d:%i' -- "$1") || return 1
    if [[ ! "$metadata" =~ ^0:600:1:([0-9]+):([1-9][0-9]*)$ ]]; then
        echo "ABORT: recovery lock must be root-owned, single-link and mode 0600: $1." >&2
        return 1
    fi
    PROVISION_LOCK_METADATA="$metadata"
}

create_provision_lock() (
    local directory="$1" expected_dir="$2" observed
    cd -P -- "$directory" || return 1
    observed=$(stat -Lc '%d:%i' -- .) || return 1
    [ "$observed" = "$expected_dir" ] || return 1
    read_provision_directory "$directory" || return 1
    [ "$PROVISION_DIR_ID" = "$expected_dir" ] || return 1
    # Atomic exclusive creation leaves one adoptable link even if this process
    # dies immediately afterwards. Explicit mode0600 also bounds default ACLs.
    python3 - <<'PY' || return "$?"
import os

os.umask(0o077)
try:
    fd = os.open("lock", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
except FileExistsError:
    pass
else:
    os.close(fd)
PY
    read_provision_directory "$directory" || return 1
    [ "$PROVISION_DIR_ID" = "$expected_dir" ] || return 1
)

guard_provisioning() {
    local directory lock_path dir_id lock_metadata fd fd_metadata
    for directory in /run/nvdriver-dev-reload-caps /run/nvidia-rs-dev-reload; do
        if [ ! -e "$directory" ] && [ ! -L "$directory" ]; then
            (umask 077; mkdir -m 700 -- "$directory") || return 1
        fi
        read_provision_directory "$directory" || return 1
        dir_id="$PROVISION_DIR_ID"
        lock_path="$directory/lock"
        if [ ! -e "$lock_path" ] && [ ! -L "$lock_path" ]; then
            create_provision_lock "$directory" "$dir_id" || return 1
        fi
        read_provision_lock "$lock_path" || return 1
        lock_metadata="$PROVISION_LOCK_METADATA"
        # Read-only open has no O_CREAT fallback if the inspected path vanishes.
        exec {fd}<"$lock_path" || return 1
        PROVISION_LOCK_FDS+=("$fd")
        read_provision_directory "$directory" || return 1
        [ "$PROVISION_DIR_ID" = "$dir_id" ] || return 1
        read_provision_lock "$lock_path" || return 1
        if [ "$PROVISION_LOCK_METADATA" != "$lock_metadata" ]; then
            echo "ABORT: recovery lock changed while opening $lock_path." >&2
            return 1
        fi
        lock_metadata="$PROVISION_LOCK_METADATA"
        fd_metadata=$(stat -Lc '%u:%a:%h:%d:%i' -- "/proc/$$/fd/$fd") || return 1
        [ "$fd_metadata" = "$lock_metadata" ] || return 1
        if ! flock -n "$fd"; then
            echo "ABORT: cannot acquire reload transaction lock; refusing device operation." >&2
            return 1
        fi
        read_provision_directory "$directory" || return 1
        [ "$PROVISION_DIR_ID" = "$dir_id" ] || return 1
        read_provision_lock "$lock_path" || return 1
        [ "$PROVISION_LOCK_METADATA" = "$lock_metadata" ] || return 1
        fd_metadata=$(stat -Lc '%u:%a:%h:%d:%i' -- "/proc/$$/fd/$fd") || return 1
        [ "$fd_metadata" = "$lock_metadata" ] || return 1
        if [ -e "$directory/journal.json" ] || [ -L "$directory/journal.json" ]; then
            echo "ABORT: recovery journal exists at $directory/journal.json; complete recovery before this device operation." >&2
            return 1
        fi
    done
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
    src_dev=$(stat -Lc '%t:%T:%d:%i' "$src") || return "$?"
    if is_mounted "$dst"; then
        local dst_dev
        dst_dev=$(stat -Lc '%t:%T:%d:%i' "$dst" 2>/dev/null || true)
        if [ "$dst_dev" = "$src_dev" ]; then
            return 0
        fi
        umount "$dst" || return "$?"
    else
        [ "$?" -eq 1 ] || return 2
    fi
    if [ -L "$dst" ]; then
        # CDI discovery requires a real bind mount for a selected alias.
        rm -f "$dst" || return "$?"
    fi
    local created_stub=0
    if [ ! -e "$dst" ]; then
        touch "$dst" || return "$?"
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
    local dst="$1" stub_id rc
    UNBIND_STUB_ID=""
    unmount_if_mounted "$dst" || return "$?"
    # Clean up empty regular-file stub created by bind_one even if already unmounted
    # (never delete real char device nodes, symlinks, or non-empty files).
    if [ ! -L "$dst" ] && [ -f "$dst" ] && [ ! -s "$dst" ]; then
        stub_id=$(stat -c '%d:%i' -- "$dst") || return "$?"
        if rm -f "$dst"; then :; else
            rc=$?
            # Only this still-identifiable failed removal can authorize using
            # an existing empty target during full-unbind rollback.
            UNBIND_STUB_ID="$stub_id"
            return "$rc"
        fi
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
    # nvidia_rs can expose /sys/module/nvidia as a symlink for standard or
    # compat major 195. Both bind and full unbind check the actual providers:
    # neither that symlink nor a presence-only module owns stock devices.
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

# The nvidia_rs_modeset compatibility link refers to the replacement module.
stock_nvidia_modeset_loaded() {
    [ -d /sys/module/nvidia_modeset ] && [ ! /sys/module/nvidia_modeset -ef /sys/module/nvidia_rs_modeset ]
}

DEVFILE_UID=0
DEVFILE_GID=0
DEVFILE_MODE_OCT="0600"
DEVFILE_POLICY_PRESENT=0
DEVFILE_POLICY_LOADED=0

is_u32_dec() {
    local v="$1"
    local LC_ALL=C
    [[ "$v" =~ ^[0-9]+$ ]] || return 1
    v="${v#"${v%%[!0]*}"}"
    [ -n "$v" ] || return 0
    [ "${#v}" -lt 10 ] && return 0
    [ "${#v}" -eq 10 ] && [[ ! "$v" > "4294967295" ]]
}

ensure_devnode_policy_loaded() {
    if [ "$DEVFILE_POLICY_LOADED" -eq 1 ]; then
        return 0
    fi
    local params="/proc/driver/nvidia/params"
    local uid="" gid="" mode_dec="" key val
    DEVFILE_UID=0
    DEVFILE_GID=0
    DEVFILE_MODE_OCT="0600"
    DEVFILE_POLICY_PRESENT=0
    if [ ! -e "$params" ]; then
        DEVFILE_POLICY_LOADED=1
        return 0
    fi
    if [ ! -r "$params" ]; then
        echo "ABORT: cannot read ${params} for device-file policy." >&2
        return 1
    fi
    while IFS=: read -r key val; do
        val="${val#"${val%%[![:space:]]*}"}"
        val="${val%"${val##*[![:space:]]}"}"
        case "$key" in
            DeviceFileUID)  uid="$val" ;;
            DeviceFileGID)  gid="$val" ;;
            DeviceFileMode) mode_dec="$val" ;;
        esac
    done < "$params"
    # Reject invalid values and the (uid_t)/(gid_t)-1 sentinel (4294967295) that GNU chown rejects.
    if ! is_u32_dec "$uid" || ! is_u32_dec "$gid" || ! is_u32_dec "$mode_dec" \
        || [ "$(( 10#$uid ))" -eq 4294967295 ] || [ "$(( 10#$gid ))" -eq 4294967295 ]; then
        echo "ABORT: incomplete or invalid DeviceFile policy in ${params}." >&2
        return 1
    fi
    DEVFILE_UID="$(( 10#$uid ))"
    DEVFILE_GID="$(( 10#$gid ))"
    # Match kernel nv_rs_devnode_initial_mode masking: keep only rw bits (0666).
    DEVFILE_MODE_OCT=$(printf '%04o' "$(( 10#$mode_dec & 0666 ))")
    DEVFILE_POLICY_PRESENT=1
    DEVFILE_POLICY_LOADED=1
}

# Applies the loaded policy to a major-195 node freshly created via `mknod -m 0000`.
# Matches kernel-open/nvidia/procfs_params.h (nv_rs_devnode_initial_mode): when procfs params
# are absent or DeviceFileMode=0 (udev-only provisioning), keep root-only 0:0/0600 rather than
# widening to 0666, and warn because mknod does not emit a kernel device-add uevent.
apply_devnode_policy_new() {
    local dst="$1"
    local target_uid="$DEVFILE_UID"
    local target_gid="$DEVFILE_GID"
    local target_mode="$DEVFILE_MODE_OCT"
    [ ! -L "$dst" ] && [ -c "$dst" ] || return 1
    if [ "$DEVFILE_POLICY_PRESENT" -eq 0 ] || [ "$target_mode" = "0000" ]; then
        target_uid=0
        target_gid=0
        target_mode="0600"
        echo "NOTE: DeviceFile policy absent or mode=0; created ${dst} at 0:0/0600 (manual/udev provisioning required for non-root access)." >&2
    fi
    # Explicit || return 1 keeps fail-closed semantics even when called via || record_alias_failure.
    chown --no-dereference -- "+$target_uid:+$target_gid" "$dst" || return 1
    chmod "$target_mode" "$dst" || return 1
}

# Ensures a major-195 char device exists at $1 with minor $2.
# Pre-existing matching major-195 nodes (e.g. created by compat_chardev_major + udev or an
# earlier bind) are preserved untouched so administrator/udev permissions are never widened or
# interrupted in place.
ensure_major195_node() {
    local dst="$1"
    local minor="$2"
    local hex_minor
    hex_minor=$(printf '%x' "$minor")
    if [ ! -L "$dst" ] && [ -c "$dst" ] && [ "$(stat -Lc '%t:%T' "$dst" 2>/dev/null || true)" = "c3:${hex_minor}" ]; then
        return 0
    fi
    ensure_devnode_policy_loaded || return 1
    unmount_if_mounted "$dst" || return 1
    rm -f "$dst" || return 1
    mknod -m 0000 "$dst" c 195 "$minor" || return 1
    if ! apply_devnode_policy_new "$dst"; then
        rm -f "$dst" || true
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
        if [ "$alias" = nvidia-modeset ] && stock_nvidia_modeset_loaded; then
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

# Unprivileged writers must not be able to replace staging directories or live
# nodes between inspection and a privileged mutation. Correct read-only layouts
# do not need this stronger requirement.
caps_directory_mutable() {
    local metadata mode observed
    caps_directory_unchanged 0 || return 1
    metadata=$(stat -Lc '%u:%a:%d:%i' -- .) || return 1
    if [[ ! "$metadata" =~ ^0:([0-7]{1,4}):([0-9]+):([1-9][0-9]*)$ ]]; then
        echo "ABORT: capability directory must be owned by root before mutation." >&2
        return 1
    fi
    mode="${BASH_REMATCH[1]}"
    observed="${BASH_REMATCH[2]}:${BASH_REMATCH[3]}"
    if [ "$observed" != "$CAPS_DIR_ID" ] || [ "$((8#$mode & 0022))" -ne 0 ]; then
        echo "ABORT: capability directory must not be group- or world-writable before mutation." >&2
        return 1
    fi
    caps_directory_unchanged 0
}

cleanup_caps_stage() {
    local stage="$1"
    # Never follow a substituted staging directory during failure cleanup.
    caps_directory_mutable || return 1
    if [ -L "$stage" ] || [ ! -d "$stage" ]; then return 1; fi
    rm -f -- "$stage/node" || return 1
    rmdir -- "$stage"
}

finish_caps_stage() {
    local status="$1" stage="$2"
    if ! cleanup_caps_stage "$stage"; then
        echo "ABORT: could not clean capability staging entry $stage." >&2
        if [ "$status" -eq 0 ]; then status=1; fi
    fi
    exit "$status"
}

read_caps_node_metadata() {
    local metadata raw_mode
    metadata=$(stat -Lc '%t:%T:%a:%u:%g:%d:%i' -- "$1") || return 1
    if [[ ! "$metadata" =~ ^([0-9a-f]+:[0-9a-f]+):([0-7]{1,4}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]{0,9}):(0|[1-9][0-9]*):([1-9][0-9]*)$ ]]; then
        echo "ABORT: invalid capability-node metadata for $1." >&2
        return 1
    fi
    CAP_NODE_DEV="${BASH_REMATCH[1]}"
    raw_mode="${BASH_REMATCH[2]}"
    CAP_NODE_UID="${BASH_REMATCH[3]}"
    CAP_NODE_GID="${BASH_REMATCH[4]}"
    CAP_NODE_ID="${BASH_REMATCH[5]}:${BASH_REMATCH[6]}"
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
    local stage cap_node="./nvidia-cap$1" expected live_major
    caps_directory_mutable || return 1
    stage=$(mktemp -d -- .nvdriver-caps.XXXXXXXX) || return 1
    trap 'finish_caps_stage "$?" "$stage"' EXIT
    caps_directory_mutable || return 1
    if [ -L "$stage" ] || [ ! -d "$stage" ]; then return 1; fi
    mknod -m 0000 -- "$stage/node" c "$major" "$minor" || return 1
    chown --no-dereference -- "+$owner_uid:+$owner_gid" "$stage/node" || return 1
    chmod "$mode" -- "$stage/node" || return 1
    read_caps_node_metadata "$stage/node" || return 1
    expected=$(printf '%x:%x' "$major" "$minor") || return 1
    if [ "$CAP_NODE_DEV" != "$expected" ] || [ "$CAP_NODE_MODE" != "$mode" ] ||
       [ "$CAP_NODE_UID" != "$owner_uid" ] || [ "$CAP_NODE_GID" != "$owner_gid" ]; then
        echo "ABORT: staged capability node does not match its required metadata." >&2
        return 1
    fi
    caps_directory_mutable || return 1
    live_major=$(read_caps_major) || return 1
    if [ "$live_major" != "$major" ]; then
        echo "ABORT: capability registration changed before publishing $cap_node." >&2
        return 1
    fi
    ln -T -- "$stage/node" "$cap_node" || return 1
)

# Shared read-only inspection for full unbind and the actual caps cleanup.
# Call in a subshell: pinning deliberately changes its working directory.
preflight_unbind_caps() {
    local caps_dir=/dev/nvidia-caps caps_major minor cap_node want_dev receipt
    CAPS_UNBIND_PRESENT=0
    CAPS_UNBIND_MINORS=()
    CAPS_UNBIND_MAJOR=""
    if [ ! -e "$caps_dir" ] && [ ! -L "$caps_dir" ]; then
        [ -z "$CAPS_EXPECTED_DIR" ] && return 0
        echo "ABORT: expected capability directory is missing." >&2
        return 1
    fi
    caps_major=$(read_caps_major) || return 1
    CAPS_UNBIND_MAJOR="$caps_major"
    pin_caps_directory "$caps_dir" 0 || return 1
    if [ -n "$CAPS_EXPECTED_DIR" ] && [ "$CAPS_DIR_ID" != "$CAPS_EXPECTED_DIR" ]; then
        echo "ABORT: refusing to remove nodes from a replacement capability directory." >&2
        return 1
    fi
    caps_directory_mutable || return 1
    CAPS_UNBIND_PRESENT=1
    # Validate the whole owned set before deleting any member.
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        if [ -L "$cap_node" ]; then
            echo "ABORT: capability link $caps_dir/nvidia-cap$minor cannot be retired safely." >&2
            return 1
        fi
        caps_node_not_mounted "$cap_node" || return 1
        [ -c "$cap_node" ] || continue
        read_caps_node_metadata "$cap_node" || return 1
        if [ -z "$caps_major" ]; then
            echo "ABORT: capability device $caps_dir/nvidia-cap$minor remains without a current registration." >&2
            return 1
        fi
        want_dev=$(printf '%x:%x' "$caps_major" "$minor") || return 1
        if [ "$CAP_NODE_DEV" != "$want_dev" ]; then
            echo "ABORT: capability device $caps_dir/nvidia-cap$minor has unproven ownership ($CAP_NODE_DEV)." >&2
            return 1
        fi
        receipt="$minor:$CAP_NODE_MODE:$CAP_NODE_UID:$CAP_NODE_GID:$CAPS_DIR_ID"
        parse_caps_receipt "$receipt" || return 1
        CAPS_UNBIND_MINORS+=("$minor")
    done
    caps_directory_unchanged 0
}

unbind_caps() (
    local caps_dir=/dev/nvidia-caps caps_major live_major minor cap_node want_dev receipt rc
    preflight_unbind_caps || return 1
    [ "$CAPS_UNBIND_PRESENT" -ne 0 ] || return 0
    caps_major="$CAPS_UNBIND_MAJOR"
    for minor in "${CAPS_UNBIND_MINORS[@]}"; do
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
        caps_directory_mutable || return 1
        # Rechecks bound races; they do not make unlink atomic with inspection.
        # A killed rm may have completed unlink without returning success.
        # Preserve its status so the journal keeps that uncertainty fenced.
        if rm -- "$cap_node" <&-; then :; else
            rc=$?
            printf 'ABORT: removal of %s/nvidia-cap%s failed (exit %s); only completed receipts authorize restoration.\n' "$caps_dir" "$minor" "$rc" >&2
            return "$rc"
        fi
        if ! printf '%s\n' "$receipt"; then
            echo "ABORT: capability node was removed but its receipt could not be delivered." >&2
            return 128
        fi
    done
    caps_directory_unchanged 0 || return 1
    for minor in 1 2 4323; do
        cap_node="./nvidia-cap$minor"
        caps_node_not_mounted "$cap_node" || return 1
        if [ -c "$cap_node" ] || [ -L "$cap_node" ]; then
            echo "ABORT: capability device path appeared during retirement: $caps_dir/nvidia-cap$minor." >&2
            return 1
        fi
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

caps_reconcile_expected() {
    local minor="$1" policy_mode
    CAP_EXPECTED_DEV=$(printf '%x:%x' "$2" "$minor") || return 1
    policy_mode=$(caps_policy_mode "$minor") || return 1
    CAP_EXPECTED_RECEIPT="${CAPS_SELECTED[$minor]:-}"
    CAP_EXPECTED_MODE="$policy_mode"
    CAP_EXPECTED_UID=0
    CAP_EXPECTED_GID=0
    if [ -n "$CAP_EXPECTED_RECEIPT" ]; then
        parse_caps_receipt "$CAP_EXPECTED_RECEIPT" || return 1
        CAP_EXPECTED_MODE=$(printf '%04o' "$((8#$RECEIPT_MODE & 8#$policy_mode))") || return 1
        CAP_EXPECTED_UID="$RECEIPT_UID"
        CAP_EXPECTED_GID="$RECEIPT_GID"
    fi
}

caps_metadata_matches_expected() {
    [ "$CAP_NODE_UID" = "$CAP_EXPECTED_UID" ] &&
    [ "$CAP_NODE_GID" = "$CAP_EXPECTED_GID" ] &&
    [ "$((8#$CAP_NODE_MODE & ~8#$CAP_EXPECTED_MODE))" -eq 0 ]
}

# Inspect again at the point of use. A preflight observation is not proof that
# udev (or another owner) has left the node unchanged until reconciliation.
inspect_caps_reconcile() {
    local cap_node="$1" linked_directory="$2"
    CAP_RECONCILE_ACTION=replace
    CAP_ENTRY_ID=""
    CAP_ENTRY_FINGERPRINT=""
    if [ -e "$cap_node" ] || [ -L "$cap_node" ]; then
        # Inode numbers can be reused after unlink; include the device number.
        CAP_ENTRY_FINGERPRINT=$(stat -c '%d:%i:%t:%T' -- "$cap_node") || return 1
        CAP_ENTRY_ID="${CAP_ENTRY_FINGERPRINT%:*:*}"
    fi
    if [ -c "$cap_node" ]; then
        read_caps_node_metadata "$cap_node" || return 1
        if [ "$CAP_NODE_DEV" = "$CAP_EXPECTED_DEV" ]; then
            # Existing correct links/mounts remain read-only uses. A receipt
            # additionally requires the saved owner and permission restrictions.
            if [ -z "$CAP_EXPECTED_RECEIPT" ] || caps_metadata_matches_expected; then
                CAP_RECONCILE_ACTION=current
                return 0
            fi
            if [ "$linked_directory" -eq 1 ] || [ -L "$cap_node" ]; then
                echo "ABORT: capability metadata cannot be changed through a link: $cap_node." >&2
                return 1
            fi
            if [ "$CAP_NODE_ID" != "$CAP_ENTRY_ID" ]; then
                echo "ABORT: capability node changed during inspection: $cap_node." >&2
                return 1
            fi
            caps_node_not_mounted "$cap_node" || return 1
            caps_directory_mutable || return 1
            CAP_RECONCILE_ACTION=metadata
            return 0
        fi
    fi
    if [ -n "$CAP_EXPECTED_RECEIPT" ] && [ -n "$CAP_ENTRY_ID" ]; then
        echo "ABORT: capability path $cap_node conflicts with its removal receipt." >&2
        return 1
    fi
    if [ "$linked_directory" -eq 1 ]; then
        echo "ABORT: $CAPS_DIR_PATH/${cap_node#./} needs repair through a linked directory." >&2
        return 1
    fi
    if [ ! -L "$cap_node" ] && [ -d "$cap_node" ]; then
        echo "ABORT: capability node $cap_node is a directory." >&2
        return 1
    fi
    caps_node_not_mounted "$cap_node" || return 1
    caps_directory_mutable || return 1
}

# Pin an existing real node with a non-dereferencing hardlink before changing
# metadata. Never chmod/chown a public path that may have been replaced by a
# foreign inode or symlink. This bounds races; it is not an atomic namespace lock.
restrict_caps_node() (
    local minor="$1" major="$2" expected_id="$3" mode="$4" owner_uid="$5" owner_gid="$6"
    local cap_node="./nvidia-cap$1" stage expected_dev live_major restricted_mode
    caps_directory_mutable || return 1
    stage=$(mktemp -d -- .nvdriver-caps.XXXXXXXX) || return 1
    trap 'finish_caps_stage "$?" "$stage"' EXIT
    caps_directory_mutable || return 1
    if [ -L "$stage" ] || [ ! -d "$stage" ]; then return 1; fi
    ln -P -T -- "$cap_node" "$stage/node" || return 1
    if [ -L "$stage/node" ] || [ ! -c "$stage/node" ]; then
        echo "ABORT: capability node changed while pinning $cap_node." >&2
        return 1
    fi
    expected_dev=$(printf '%x:%x' "$major" "$minor") || return 1
    read_caps_node_metadata "$stage/node" || return 1
    if [ "$CAP_NODE_ID" != "$expected_id" ] || [ "$CAP_NODE_DEV" != "$expected_dev" ]; then
        echo "ABORT: capability identity changed while pinning $cap_node." >&2
        return 1
    fi
    caps_directory_unchanged 0 || return 1
    if [ -L "$cap_node" ] || [ ! -c "$cap_node" ]; then return 1; fi
    read_caps_node_metadata "$cap_node" || return 1
    if [ "$CAP_NODE_ID" != "$expected_id" ] || [ "$CAP_NODE_DEV" != "$expected_dev" ]; then
        echo "ABORT: capability path changed before restricting $cap_node." >&2
        return 1
    fi
    caps_node_not_mounted "$cap_node" || return 1
    live_major=$(read_caps_major) || return 1
    [ "$live_major" = "$major" ] || return 1
    # Preserve any additional restrictions already applied by the new driver.
    restricted_mode=$(printf '%04o' "$((8#$mode & 8#$CAP_NODE_MODE))") || return 1
    # Narrow access before changing the owner. A failed chown then leaves the
    # intended restriction available for retry, rather than a transient 0000
    # mode that is indistinguishable from an administrator's stricter policy.
    caps_directory_mutable || return 1
    chmod "$restricted_mode" -- "$stage/node" || return 1
    chown --no-dereference -- "+$owner_uid:+$owner_gid" "$stage/node" || return 1
    read_caps_node_metadata "$stage/node" || return 1
    if [ "$CAP_NODE_ID" != "$expected_id" ] || [ "$CAP_NODE_DEV" != "$expected_dev" ] ||
       [ "$CAP_NODE_MODE" != "$restricted_mode" ] || [ "$CAP_NODE_UID" != "$owner_uid" ] ||
       [ "$CAP_NODE_GID" != "$owner_gid" ]; then
        echo "ABORT: capability metadata restoration failed for $cap_node." >&2
        return 1
    fi
    caps_directory_unchanged 0 || return 1
    if [ -L "$cap_node" ] || [ ! -c "$cap_node" ]; then return 1; fi
    read_caps_node_metadata "$cap_node" || return 1
    [ "$CAP_NODE_ID" = "$expected_id" ] && [ "$CAP_NODE_DEV" = "$expected_dev" ] &&
    [ "$CAP_NODE_MODE" = "$restricted_mode" ] && [ "$CAP_NODE_UID" = "$owner_uid" ] &&
    [ "$CAP_NODE_GID" = "$owner_gid" ]
)

reconcile_caps() (
    local caps_dir=/dev/nvidia-caps caps_major live_major minor cap_node
    local check_only=${1:-} linked_directory=0 reconcile_status=0 current_id needs_mutation=0
    local -A preflight_entries=()
    local -a reconcile_minors=(1 2 4323)
    if [ "$CAPS_ONLY_REMOVED" -ne 0 ]; then
        reconcile_minors=()
        for minor in 1 2 4323; do
            [ -z "${CAPS_SELECTED[$minor]:-}" ] || reconcile_minors+=("$minor")
        done
        # Recovery of an empty removal set is a no-op, including an absent directory.
        [ "${#reconcile_minors[@]}" -ne 0 ] || return 0
    fi
    caps_major=$(read_caps_major) || return 1
    if [ -z "$caps_major" ]; then
        [ "${#CAPS_TO_RESTORE[@]}" -eq 0 ] && return 0
        echo "ABORT: cannot reconcile saved capability nodes without a current registration." >&2
        return 1
    fi
    if [ "${#CAPS_TO_RESTORE[@]}" -ne 0 ]; then
        # Receipt identity is checked before creating any default nodes.
        pin_caps_directory "$caps_dir" 0 || return 1
        if [ "$CAPS_DIR_ID" != "$CAPS_RECEIPT_DIR" ]; then
            echo "ABORT: refusing to reconcile into a replacement capability directory." >&2
            return 1
        fi
    else
        if [ -L "$caps_dir" ]; then
            linked_directory=1
        elif [ ! -e "$caps_dir" ]; then
            [ "$check_only" != --check-only ] || return 0
            mkdir -p -m 755 -- "$caps_dir" || return 1
        fi
        pin_caps_directory "$caps_dir" 1 || return 1
    fi
    for minor in "${reconcile_minors[@]}"; do
        cap_node="./nvidia-cap$minor"
        caps_reconcile_expected "$minor" "$caps_major" || return 1
        inspect_caps_reconcile "$cap_node" "$linked_directory" || return 1
        [ "$CAP_RECONCILE_ACTION" = current ] || needs_mutation=1
        preflight_entries["$minor"]="$CAP_ENTRY_FINGERPRINT"
    done
    caps_directory_unchanged "$linked_directory" || return 1
    if [ "$needs_mutation" -ne 0 ]; then caps_directory_mutable || return 1; fi
    [ "$check_only" != --check-only ] || return 0
    for minor in "${reconcile_minors[@]}"; do
        cap_node="./nvidia-cap$minor"
        caps_directory_unchanged "$linked_directory" || return 1
        live_major=$(read_caps_major) || return 1
        if [ "$live_major" != "$caps_major" ]; then
            echo "ABORT: capability registration changed during reconciliation." >&2
            return 1
        fi
        caps_reconcile_expected "$minor" "$caps_major" || return 1
        if ! inspect_caps_reconcile "$cap_node" "$linked_directory"; then
            reconcile_status=1
            continue
        fi
        # The current observation, never the cached preflight result, decides.
        [ "$CAP_RECONCILE_ACTION" != current ] || continue
        if [ -n "$CAP_ENTRY_ID" ] &&
           [ "$CAP_ENTRY_FINGERPRINT" != "${preflight_entries[$minor]:-}" ]; then
            echo "ABORT: capability path was replaced after preflight: $cap_node." >&2
            reconcile_status=1
            continue
        fi
        if [ "$CAP_RECONCILE_ACTION" = metadata ]; then
            restrict_caps_node "$minor" "$caps_major" "$CAP_ENTRY_ID" "$CAP_EXPECTED_MODE" \
                "$CAP_EXPECTED_UID" "$CAP_EXPECTED_GID" || reconcile_status=1
            continue
        fi
        if [ -n "$CAP_ENTRY_ID" ]; then
            current_id=$(stat -c '%d:%i:%t:%T' -- "$cap_node") || { reconcile_status=1; continue; }
            if [ "$current_id" != "$CAP_ENTRY_FINGERPRINT" ]; then
                echo "ABORT: capability path changed before repair: $cap_node." >&2
                reconcile_status=1
                continue
            fi
            caps_directory_mutable || { reconcile_status=1; continue; }
            rm -- "$cap_node" <&- || { reconcile_status=1; continue; }
        fi
        create_caps_node "$minor" "$caps_major" "$CAP_EXPECTED_MODE" \
            "$CAP_EXPECTED_UID" "$CAP_EXPECTED_GID" || reconcile_status=1
    done
    caps_directory_unchanged "$linked_directory" || return 1
    live_major=$(read_caps_major) || return 1
    [ "$live_major" = "$caps_major" ] || return 1
    for minor in "${reconcile_minors[@]}"; do
        caps_reconcile_expected "$minor" "$caps_major" || return 1
        if ! inspect_caps_reconcile "./nvidia-cap$minor" "$linked_directory" ||
           [ "$CAP_RECONCILE_ACTION" != current ]; then
            echo "ABORT: capability node nvidia-cap$minor was not reconciled." >&2
            reconcile_status=1
        fi
    done
    caps_directory_unchanged "$linked_directory" || return 1
    live_major=$(read_caps_major) || return 1
    if [ "$live_major" != "$caps_major" ]; then
        echo "ABORT: capability registration changed during the final node audit." >&2
        return 1
    fi
    return "$reconcile_status"
)

check_caps_layout() (
    local caps_dir=/dev/nvidia-caps minor cap_node
    if [ ! -e "$caps_dir" ] && [ ! -L "$caps_dir" ]; then return 0; fi
    if [ -L "$caps_dir" ]; then
        echo "ABORT: prepare a real $caps_dir directory before installing, or set BIND_DEV_NODES=0." >&2
        return 1
    fi
    pin_caps_directory "$caps_dir" 0 || return 1
    caps_directory_mutable || return 1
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
        caps_node_not_mounted "$cap_node" || remaining=1
        if [ -c "$cap_node" ] || [ -L "$cap_node" ]; then
            echo "ABORT: capability device path remains: $caps_dir/nvidia-cap$minor; ownership was not established." >&2
            remaining=1
        fi
    done
    caps_directory_unchanged 1 || remaining=1
    return "$remaining"
)

# A deleted source can leave a bind mount on its alias. Recognize only a
# single mount of that alias's exact deleted node on the /dev filesystem.
# Full unbind still requires a recoverable current inode for rollback.
stale_alias_mount() {
    awk -v dst="$1" -v dir="${1%/*}" -v root="/${2##*/}//deleted" '
        $5 == dir { dev = $3; dirs++ }
        $5 == dst { mnt = $3 " " $4; n++ }
        END { exit !(dirs == 1 && n == 1 && mnt == dev " " root) }
    ' /proc/self/mountinfo 2>/dev/null
}

# Full unbind owns both transaction locks. Preserve only the mounted canonical
# aliases whose live source identity can be reproduced without guessing.
snapshot_unbind_aliases() {
    local dst alias src source_id target_id rc
    for dst in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
        [ -e "$dst" ] || [ -L "$dst" ] || continue
        alias="${dst##*/}"
        [[ "$alias" =~ ^nvidia(ctl|-uvm|-modeset|0|[1-9][0-9]{0,9})$ ]] || continue
        FULL_UNBIND_PATHS+=("$dst")
        if is_mounted "$dst"; then
            src=$(alias_source "$alias") || return 1
            if [ "$MODE" = --list-bound ] && { [ -L "$src" ] || [ -L "$dst" ]; }; then
                echo "ABORT: refusing unrelated mount at $dst (symlink)." >&2
                return 1
            fi
            if [ "$MODE" = --list-bound ] && [ -c "$dst" ] && stale_alias_mount "$dst" "$src"; then
                FULL_UNBIND_MOUNTED+=("$alias")
                continue
            fi
            if [ ! -c "$src" ] || [ ! -c "$dst" ]; then
                echo "ABORT: mounted alias $dst has no recoverable current driver source." >&2
                return 1
            fi
            source_id=$(stat -Lc '%t:%T:%d:%i' -- "$src") || return 1
            target_id=$(stat -Lc '%t:%T:%d:%i' -- "$dst") || return 1
            if [ "$source_id" != "$target_id" ]; then
                echo "ABORT: mounted alias $dst does not match its current driver source." >&2
                return 1
            fi
            FULL_UNBIND_MOUNTED+=("$alias")
            FULL_UNBIND_SOURCE_IDS["$alias"]="$source_id"
        else
            rc=$?
            [ "$rc" -eq 1 ] || return "$rc"
        fi
    done
}

restore_unbind_aliases() (
    local alias src dst expected observed stub_id rc restore_status=0
    SELECTIVE=1
    for alias in "${FULL_UNBIND_MOUNTED[@]}"; do
        src=$(alias_source "$alias") || { restore_status=1; continue; }
        dst="/dev/$alias"
        expected="${FULL_UNBIND_SOURCE_IDS[$alias]}"
        if [ ! -c "$src" ] || ! observed=$(stat -Lc '%t:%T:%d:%i' -- "$src") ||
           [ "$observed" != "$expected" ]; then
            echo "ABORT: cannot restore $dst because its original source changed." >&2
            restore_status=1
            continue
        fi
        if is_mounted "$dst"; then
            if ! observed=$(stat -Lc '%t:%T:%d:%i' -- "$dst") || [ "$observed" != "$expected" ]; then
                echo "ABORT: refusing to replace an unexpected mount at $dst during rollback." >&2
                restore_status=1
            fi
            continue
        else
            rc=$?
            if [ "$rc" -ne 1 ]; then restore_status=1; continue; fi
        fi
        if [ -L "$dst" ]; then
            echo "ABORT: refusing to replace a new link at $dst during rollback." >&2
            restore_status=1
            continue
        fi
        if [ -e "$dst" ]; then
            stub_id="${FULL_UNBIND_STUB_IDS[$alias]:-}"
            if [ -z "$stub_id" ] || [ ! -f "$dst" ] || [ -s "$dst" ] ||
               ! observed=$(stat -c '%d:%i' -- "$dst") || [ "$observed" != "$stub_id" ]; then
                echo "ABORT: refusing to cover an unexpected path at $dst during rollback." >&2
                restore_status=1
                continue
            fi
        fi
        if ! bind_one "$src" "$dst"; then
            echo "ABORT: failed to restore original mounted alias $dst." >&2
            restore_status=1
            continue
        fi
        if ! is_mounted "$dst" || ! observed=$(stat -Lc '%t:%T:%d:%i' -- "$dst") ||
           [ "$observed" != "$expected" ]; then
            echo "ABORT: restored alias $dst does not match its original source." >&2
            restore_status=1
        fi
    done
    return "$restore_status"
)

restore_unbind_caps() (
    local receipt receipt_dir
    local -a receipts=()
    local -A seen=()
    [ -n "$1" ] || return 0
    CAPS_RECEIPT_DIR=""
    while IFS= read -r receipt; do
        parse_caps_receipt "$receipt" || return 1
        [ -z "${seen[$RECEIPT_MINOR]:-}" ] || return 1
        seen["$RECEIPT_MINOR"]=1
        receipt_dir="$RECEIPT_DIR_DEV:$RECEIPT_DIR_INO"
        [ -z "$CAPS_RECEIPT_DIR" ] || [ "$CAPS_RECEIPT_DIR" = "$receipt_dir" ] || return 1
        CAPS_RECEIPT_DIR="$receipt_dir"
        receipts+=("$receipt")
    done <<< "$1"
    restore_caps "${receipts[@]}"
)

full_unbind() (
    local dst alias src expected observed rc status=0 caps_receipts=""
    local -a FULL_UNBIND_PATHS=() FULL_UNBIND_MOUNTED=()
    local -A FULL_UNBIND_SOURCE_IDS=() FULL_UNBIND_STUB_IDS=()
    if [ -e /dev/nvidia-caps ] || [ -L /dev/nvidia-caps ]; then
        check_binding_environment || return 1
    fi
    (preflight_unbind_caps) || return 1
    snapshot_unbind_aliases || return 1
    # A caps failure must not first remove working aliases. Roll back only the
    # confirmed removal receipts; an uncertain unlink never grants defaults.
    caps_receipts=$(unbind_caps) || status=$?
    if [ "$status" -eq 0 ]; then
        for dst in "${FULL_UNBIND_PATHS[@]}"; do
            alias="${dst##*/}"
            expected="${FULL_UNBIND_SOURCE_IDS[$alias]:-}"
            if is_mounted "$dst"; then
                src=$(alias_source "$alias") || { status=1; break; }
                if [ -z "$expected" ] || [ ! -c "$src" ] ||
                   ! observed=$(stat -Lc '%t:%T:%d:%i' -- "$src") || [ "$observed" != "$expected" ] ||
                   ! observed=$(stat -Lc '%t:%T:%d:%i' -- "$dst") || [ "$observed" != "$expected" ]; then
                    echo "ABORT: alias $dst changed before retirement." >&2
                    status=1
                    break
                fi
            else
                rc=$?
                if [ "$rc" -ne 1 ] || [ -n "$expected" ]; then
                    echo "ABORT: alias $dst lost its original mount before retirement." >&2
                    status=1
                    break
                fi
            fi
            if unbind_one "$dst"; then :; else
                status=$?
                if [ -n "$UNBIND_STUB_ID" ]; then
                    FULL_UNBIND_STUB_IDS["$alias"]="$UNBIND_STUB_ID"
                fi
                echo "ABORT: failed to retire alias $dst; restoring the original mounted set." >&2
                break
            fi
        done
        if [ "$status" -eq 0 ]; then report_remaining_caps || status=$?; fi
    else
        echo "ABORT: capability cleanup failed; original aliases remain mounted." >&2
    fi
    if [ "$status" -ne 0 ]; then
        restore_unbind_aliases || echo "ABORT: original mounted aliases could not all be restored." >&2
        if ! restore_unbind_caps "$caps_receipts"; then
            printf 'ABORT: capability rollback is incomplete; retain these confirmed removal receipts:\n%s\n' "$caps_receipts" >&2
        fi
    fi
    return "$status"
)

case "$MODE" in
    --bind)
        # A bind-mount made inside a container/unshare mount namespace is invisible to the host: nvidia-smi
        # still enumerates, but cuInit then fails with NO_DEVICE (#367). Refuse unless explicitly overridden.
        # PID 1 of a container with its own PID namespace shares the container's mount namespace, so the
        # namespace comparison alone misses that case; the container markers cover it.
        if [ "${NV_RS_BIND_ALLOW_NONHOST_NS:-0}" != 1 ] \
            && { [ -e /.dockerenv ] || [ -e /run/.containerenv ] \
                || { [ -e /proc/1/ns/mnt ] && [ -e /proc/self/ns/mnt ] \
                    && [ ! /proc/1/ns/mnt -ef /proc/self/ns/mnt ]; }; }; then
            echo "ABORT: not in the host mount namespace (container marker present or mount namespace differs from PID 1); bind mounts would not reach host processes. Run on the host, or set NV_RS_BIND_ALLOW_NONHOST_NS=1 to bind for this namespace only." >&2
            exit 1
        fi
        check_binding_environment || exit 1
        if [ "$SELECTIVE" -eq 1 ]; then
            validate_selected_sources || exit 1
        else
            guard_provisioning || exit 1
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
                ensure_major195_node /dev/nvidiactl 255 || record_alias_failure
            else
                bind_one /dev/nvidia-rs-rmapi-ctl /dev/nvidiactl || record_alias_failure
            fi
        fi
        if [ "$NATIVE_GPU" -eq 1 ]; then
            for src in /dev/nvidia-rs-rmapi-gpu[0-9]*; do
                [ -c "$src" ] || continue
                idx="${src#/dev/nvidia-rs-rmapi-gpu}"
                selected "nvidia${idx}" || continue
                ensure_major195_node "/dev/nvidia${idx}" "$idx" || record_alias_failure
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
        if selected nvidia-modeset && [ -c /dev/nvidia-rs-modeset ] && ! stock_nvidia_modeset_loaded; then
            bind_one /dev/nvidia-rs-modeset /dev/nvidia-modeset
        fi
        if [ "$SELECTIVE" -eq 1 ]; then
            verify_selected_aliases || exit 1
        else
            reconcile_caps || exit 1
        fi
        exit "$ALIAS_FAILED"
        ;;
    --list-bound)
        declare -a FULL_UNBIND_PATHS=() FULL_UNBIND_MOUNTED=()
        declare -A FULL_UNBIND_SOURCE_IDS=()
        snapshot_unbind_aliases || exit 1
        for alias in "${FULL_UNBIND_MOUNTED[@]}"; do
            printf '%s\n' "$alias"
        done
        ;;
    --check-recovery)
        guard_provisioning || exit 1
        ;;
    --check-layout)
        guard_provisioning || exit 1
        check_caps_layout || exit 1
        ;;
    --reconcile-caps)
        check_binding_environment || exit 1
        if [ "$CAPS_ONLY_REMOVED" -eq 0 ]; then guard_provisioning || exit 1; fi
        reconcile_caps || exit 1
        ;;
    --unbind-caps)
        check_binding_environment || exit 1
        unbind_caps || exit "$?"
        ;;
    --restore-caps)
        check_binding_environment || exit 1
        restore_caps "${CAPS_TO_RESTORE[@]}" || exit 1
        ;;
    --unbind)
        if [ "$SELECTIVE" -eq 0 ]; then
            guard_provisioning || exit 1
            full_unbind || exit "$?"
        else
            for dst in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
                [ -e "$dst" ] || continue
                selected "${dst##*/}" || continue
                unbind_one "$dst"
            done
        fi
        ;;
esac
