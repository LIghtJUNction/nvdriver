#!/bin/sh
# Replaces the loaded nvidia_rs with a fresh build, without a reboot.
#
#   NV_RS_DEV_RELOAD_BDF=0000:01:00.0 sh tools/dev_reload.sh [path/to/nvidia_rs.ko] [extra module parameters...]
#
# NV_RS_DEV_RELOAD_BDF is required and names the only GPU this script may unbind; it also becomes
# pci_target. Nothing else is bound or reset. Extra parameters are passed to insmod as given
# (for example dyndbg=+p, which needs CONFIG_DYNAMIC_DEBUG).
#
# Needs development mode (tools/dev_mode.sh on): any process holding a node pins the module.
# The runtime thread keeps a module reference while a GPU is bound, so the script first
# unbinds the GPU from nvidia_rs (the driver's own remove/teardown path) and then rmmods.
# Only pci_target and runtime_engines are defaulted (modprobe.d is not read); pass overrides as
# arguments, with or without a leading module path. An enabled UVM sysfs alias is carried over.
# A wedged GSP-RM makes unbind/rmmod wait forever; the script then reports it and leaves
# the stuck command behind.
set -u
cd "$(dirname "$0")/.." || exit 2
# Opt-in: the reload unbinds a GPU from nvidia_rs, so it must be told which single device it may touch.
# On a multi-GPU or data-center host this script never runs unless that is set deliberately.
NV_RS_DEV_RELOAD_BDF=${NV_RS_DEV_RELOAD_BDF:-}
case "$NV_RS_DEV_RELOAD_BDF" in
[0-9a-f][0-9a-f][0-9a-f][0-9a-f]:[0-9a-f][0-9a-f]:[0-9a-f][0-9a-f].[0-7]) ;;
*) echo "refusing: set NV_RS_DEV_RELOAD_BDF=<lowercase domain:bus:dev.fn> (the one GPU this reload may unbind)" >&2; exit 2 ;;
esac
[ -d "/sys/bus/pci/devices/$NV_RS_DEV_RELOAD_BDF" ] || { echo "refusing: PCI device $NV_RS_DEV_RELOAD_BDF does not exist" >&2; exit 2; }
# Hold the lifecycle and recovery locks across the whole reload, including
# background workers that outlive a timeout. Preserve the original recovery plan.
caps_state() { python3 tools/dev_reload_caps.py "$@"; }
if [ "${1:-}" = --nv-rs-caps-locked ]; then
    shift
    caps_state check-lock || exit "$?"
else
    exec sudo -- python3 tools/dev_reload_caps.py run \
        "$NV_RS_DEV_RELOAD_BDF" "${NV_RS_CUDA_LIBDIR:-}" -- "$@"
fi
RECOVERY=0
NEW_PLAN=0
CLEANUP_PENDING=0
CAPS_REMOVED=""
SAVED_ALIASES=""
PERSISTED=0
UVM_SYSFS_COMPAT=unknown
RELOAD_MODESET=0
RELOAD_DRM=0
MODESET_ARGS=""
DRM_ARGS=""
load_original_plan() {
    ORIGINAL_PLAN=$(caps_state plan "$NV_RS_DEV_RELOAD_BDF") || return "$?"
    [ -n "$ORIGINAL_PLAN" ] || return 0
    RECOVERY=1
    # Eight validated data lines, never shell source. The last flag is
    # always nonempty, so an empty DRM parameter list survives substitution.
    {
        IFS= read -r CLEANUP_PENDING
        IFS= read -r PERSISTED
        IFS= read -r SAVED_ALIASES
        IFS= read -r RELOAD_MODESET
        IFS= read -r MODESET_ARGS
        IFS= read -r RELOAD_DRM
        IFS= read -r DRM_ARGS
        IFS= read -r UVM_SYSFS_COMPAT
    } <<EOF
$ORIGINAL_PLAN

EOF
}
load_original_plan || exit "$?"
if [ "$RECOVERY" -ne 0 ] && [ "$CLEANUP_PENDING" -eq 0 ]; then
    CAPS_REMOVED=$(caps_state load "$NV_RS_DEV_RELOAD_BDF" --check-directory) || exit "$?"
fi
for d in /sys/bus/pci/drivers/nvidia_rs/*:*:*.*; do
    [ -e "$d" ] || continue
    [ "${d##*/}" = "$NV_RS_DEV_RELOAD_BDF" ] || { echo "refusing: nvidia_rs is also bound to ${d##*/}; only $NV_RS_DEV_RELOAD_BDF is allowed"; exit 2; }
done
KO=kernel-open/nvidia_rs.ko
# A leading name=value is a module parameter, not the module path.
case "${1:-}" in ""|*=*) ;; *) KO=$1; shift ;; esac
KO_DIR=$(dirname "$KO")
MODESET_KO="$KO_DIR/nvidia_rs_modeset.ko"
DRM_KO="$KO_DIR/nvidia_rs_drm.ko"
set -- "pci_target=$NV_RS_DEV_RELOAD_BDF" runtime_engines=1 "$@"
STAMP=$(date '+%Y-%m-%d %H:%M:%S')

read_bool_param() {
    if [ -r "$1" ]; then
        case "$(cat "$1" 2>/dev/null)" in
            Y|y|1) echo 1 ;;
            N|n|0) echo 0 ;;
        esac
    fi
}

# A saved original value wins even if a failed attempt removed or replaced
# the core. Older journals lack this flag; retain the live-state fallback
# rather than inventing an original setting.
if [ "$UVM_SYSFS_COMPAT" = unknown ]; then
    v=$(read_bool_param /sys/module/nvidia_rs/parameters/uvm_sysfs_compat)
    case "$v" in 0|1) UVM_SYSFS_COMPAT=$v ;; esac
fi
case "$UVM_SYSFS_COMPAT" in
    0|1) set -- "uvm_sysfs_compat=$UVM_SYSFS_COMPAT" "$@" ;;
esac

if [ "$RECOVERY" -eq 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; then
    [ -f "$MODESET_KO" ] || { echo "missing $MODESET_KO (needed to reload loaded nvidia_rs_modeset)"; exit 2; }
    RELOAD_MODESET=1
    v=$(read_bool_param /sys/module/nvidia_rs_modeset/parameters/virtual_display)
    [ -n "$v" ] && MODESET_ARGS="$MODESET_ARGS virtual_display=$v"
    if [ -r /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb ]; then
        v=$(cat /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb 2>/dev/null)
        case "$v" in ''|*[!0-9]*) ;; *) MODESET_ARGS="$MODESET_ARGS max_alloc_mb=$v" ;; esac
    fi
fi

if [ "$RECOVERY" -eq 0 ] && [ -e /sys/module/nvidia_rs_drm ]; then
    [ -f "$DRM_KO" ] || { echo "missing $DRM_KO (needed to reload loaded nvidia_rs_drm)"; exit 2; }
    RELOAD_DRM=1
    for p in modeset fbdev compat_drm_name; do
        v=$(read_bool_param "/sys/module/nvidia_rs_drm/parameters/$p")
        [ -n "$v" ] && DRM_ARGS="$DRM_ARGS $p=$v"
    done
fi

sh tools/dev_health.sh pre || { echo "health check failed: no reload attempted"; exit 1; }

holders() {
    for p in /proc/[0-9]*; do
        if sudo ls -l "$p/fd" 2>/dev/null | grep -Eq 'nvidia-rs|/dev/nvidia(ctl|[0-9]|-uvm|-modeset)'; then
            echo "  ${p#/proc/} $(cat "$p/comm" 2>/dev/null)"
        fi
    done
}

rmmod_wait() {
    mod="$1"
    sudo rmmod "$mod" &
    RMMOD=$!
    i=0
    while kill -0 "$RMMOD" 2>/dev/null && [ "$i" -lt 60 ]; do sleep 1; i=$((i + 1)); done
    if kill -0 "$RMMOD" 2>/dev/null; then
        echo "rmmod $mod has not returned after 60 s."
        sudo journalctl -k --no-pager --since "$STAMP" | tail -20
        return 124
    fi
    wait "$RMMOD" || {
        echo "rmmod $mod failed"
        sudo journalctl -k --no-pager --since "$STAMP" | tail -20
        return 1
    }
    [ -e "/sys/module/$mod" ] && { echo "$mod is still loaded"; return 1; }
    return 0
}

valid_alias() {
    case "$1" in
        nvidiactl|nvidia-uvm|nvidia-modeset) return 0 ;;
        nvidia0|nvidia[1-9]*)
            alias_index=${1#nvidia}
            case "$alias_index" in *[!0-9]*) return 1 ;; esac
            [ "${#alias_index}" -le 10 ]
            ;;
        *) return 1 ;;
    esac
}

snapshot_aliases() {
    for alias_path in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
        alias_name=${alias_path##*/}
        valid_alias "$alias_name" || continue
        [ -e "$alias_path" ] || [ -L "$alias_path" ] || continue
        if mountpoint --nofollow -q -- "$alias_path" 2>/dev/null; then
            printf '%s\n' "$alias_name"
        else
            alias_rc=$?
            if [ "$alias_rc" -ne 32 ]; then
                echo "cannot inspect device alias $alias_path (mountpoint exit $alias_rc)" >&2
                return 1
            fi
        fi
    done
    return 0
}

apply_saved_aliases() (
    alias_mode=$1
    [ -n "$SAVED_ALIASES" ] || exit 0
    set -f
    # Only validated basenames enter this whitespace-separated snapshot.
    # Keep splitting and positional parameters local to this subshell.
    # shellcheck disable=SC2086
    set -- $SAVED_ALIASES
    if [ "$alias_mode" = --bind ]; then
        alias_status=0
        # A missing source must not prevent recovery of the other saved aliases.
        for alias_name do
            if ! sudo bash tools/bind_dev_nodes.sh --bind --only "$alias_name"; then
                echo "failed to restore /dev/$alias_name" >&2
                alias_status=1
            fi
        done
        exit "$alias_status"
    fi
    sudo bash tools/bind_dev_nodes.sh "$alias_mode" --only "$@"
)

restore_saved_devices() (
    restore_status=0
    apply_saved_aliases --bind || restore_status=1
    # Capability nodes and standard aliases can recover independently.
    if [ "${1:-}" = reload ]; then
        caps_mode=--reconcile-caps
    elif [ -n "$CAPS_REMOVED" ]; then
        caps_mode=--restore-caps
    else
        exit "$restore_status"
    fi
    set -f
    # Preserve ownership and restrictions when the new driver has a new major,
    # as well as during rollback. The helper validates each opaque receipt and
    # its original directory; a failed receipt must never use default metadata.
    # Keep receipt splitting and positional arguments in this subshell.
    # shellcheck disable=SC2086
    set -- $CAPS_REMOVED
    if [ "$caps_mode" = --reconcile-caps ]; then
        # Reload restores the saved set; absent capabilities are not a request
        # to provision the new driver's default nodes.
        set -- --only-removed "$@"
    fi
    if ! sudo bash tools/bind_dev_nodes.sh "$caps_mode" "$@"; then
        echo "failed to restore capability device nodes ($caps_mode)" >&2
        restore_status=1
    fi
    exit "$restore_status"
)

restore_display_modules() (
    restore_status=0
    if [ "$RELOAD_MODESET" -ne 0 ] && [ ! -e /sys/module/nvidia_rs_modeset ]; then
        # shellcheck disable=SC2086
        sudo insmod "$MODESET_KO" $MODESET_ARGS || restore_status=1
    fi
    if [ "$restore_status" -eq 0 ] && [ "$RELOAD_DRM" -ne 0 ] && [ ! -e /sys/module/nvidia_rs_drm ]; then
        # shellcheck disable=SC2086
        sudo insmod "$DRM_KO" $DRM_ARGS || restore_status=1
    fi
    exit "$restore_status"
)

restore_persistence() {
    [ "$PERSISTED" -ne 0 ] || return 0
    if ! sudo systemctl start nvidia-persistenced 2>/dev/null; then
        echo "failed to restore the active persistence service" >&2
        return 1
    fi
    restored_persistence=$(caps_state persistence) || return 1
    if [ "$restored_persistence" -ne 1 ]; then
        echo "failed to restore the active persistence service" >&2
        return 1
    fi
}

check_display_dependencies() {
    # Replay flags describe the original snapshot, not everything an operator
    # may have loaded since a failed attempt. Do not detach beneath new users.
    if { [ "$RELOAD_MODESET" -eq 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; } ||
       { [ "$RELOAD_DRM" -eq 0 ] && [ -e /sys/module/nvidia_rs_drm ]; }; then
        echo "refusing: live display module was not in the original reload plan" >&2
        return 1
    fi
}

original_persistence_restored() {
    restore_persistence || return 1
    # Missing units are a confirmed inactive state; failed queries are not.
    restored_persistence=$(caps_state persistence) || return 1
    if [ "$restored_persistence" -ne "$PERSISTED" ]; then
        echo "persistence service does not match the original reload plan" >&2
        return 1
    fi
}

if [ "$CLEANUP_PENDING" -ne 0 ]; then
    # A new supervisor could acquire the lock only after every old holder
    # exited. Restore independent resources from the original plan, while the
    # uncertain capability handoff stays fenced. Never start new core teardown.
    if [ ! -e /sys/module/nvidia_rs ] ||
       [ ! -e "/sys/bus/pci/drivers/nvidia_rs/$NV_RS_DEV_RELOAD_BDF" ]; then
        echo "capability cleanup was interrupted; original core is not live and bound, retaining recovery plan" >&2
        exit 2
    fi
    echo "capability cleanup was interrupted; restoring saved display, aliases and persistence only" >&2
    restore_display_modules || echo "failed to restore display modules" >&2
    apply_saved_aliases --bind || echo "failed to restore all original device aliases" >&2
    restore_persistence
    exit 2
fi

[ -f "$KO" ] || { echo "missing $KO (make CONFIG_DEBUG_INFO_BTF_MODULES= modules)"; exit 2; }
if [ "$RELOAD_MODESET" -ne 0 ] && [ ! -f "$MODESET_KO" ]; then
    echo "missing $MODESET_KO (needed to restore original nvidia_rs_modeset)" >&2
    exit 2
fi
if [ "$RELOAD_DRM" -ne 0 ] && [ ! -f "$DRM_KO" ]; then
    echo "missing $DRM_KO (needed to restore original nvidia_rs_drm)" >&2
    exit 2
fi
check_display_dependencies || exit 2
if [ "$RECOVERY" -ne 0 ]; then
    # A different installed helper can invalidate the deployment prerequisite
    # between attempts. Pending, independent recovery above stays available.
    caps_state check-service || exit "$?"
fi
if [ "$RECOVERY" -eq 0 ]; then
    # Persist the original snapshot before service stop, display removal or
    # alias changes. Retries must not replace it with the degraded live state.
    if [ -e /sys/module/nvidia_rs ]; then
        SAVED_ALIASES=$(snapshot_aliases) || exit 1
    fi
    PERSISTED=$(caps_state persistence) || exit "$?"
    caps_state record "$NV_RS_DEV_RELOAD_BDF" "$PERSISTED" "$SAVED_ALIASES" \
        "$RELOAD_MODESET" "$MODESET_ARGS" "$RELOAD_DRM" "$DRM_ARGS" "$UVM_SYSFS_COMPAT" || exit "$?"
    NEW_PLAN=1
    load_original_plan || exit "$?"
    [ "$RECOVERY" -ne 0 ] || { echo "original recovery plan is missing" >&2; exit 2; }
fi
if [ -e /sys/module/nvidia_rs ]; then
    REMOVE_DISPLAY=0
    if { [ "$RELOAD_DRM" -ne 0 ] && [ -e /sys/module/nvidia_rs_drm ]; } ||
       { [ "$RELOAD_MODESET" -ne 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; }; then
        REMOVE_DISPLAY=1
    fi
    sudo systemctl stop nvidia-persistenced 2>/dev/null
    H=$(holders)
    if [ -n "$H" ]; then
        echo "these processes hold nvidia_rs nodes; close them first:"
        echo "$H"
        # Nothing was torn down yet: put the service back.
        if original_persistence_restored && [ "$NEW_PLAN" -ne 0 ]; then
            caps_state clear "$NV_RS_DEV_RELOAD_BDF" || echo "original recovery plan retained" >&2
        fi
        exit 1
    fi
    if [ "$REMOVE_DISPLAY" -ne 0 ]; then
        # A display rmmod can outlive this invocation. Keep the original nodes
        # and service available while a timeout worker remains in flight.
        restore_persistence || exit 1
    fi
    if [ "$RELOAD_DRM" -ne 0 ] && [ -e /sys/module/nvidia_rs_drm ]; then
        rmmod_rc=0
        rmmod_wait nvidia_rs_drm || rmmod_rc=$?
        if [ "$rmmod_rc" -ne 0 ]; then
            if [ "$rmmod_rc" -ne 124 ]; then
                restore_display_modules || echo "failed to restore display modules" >&2
                restore_saved_devices || echo "failed to restore all original device nodes" >&2
            fi
            exit 1
        fi
    fi
    if [ "$RELOAD_MODESET" -ne 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; then
        rmmod_rc=0
        rmmod_wait nvidia_rs_modeset || rmmod_rc=$?
        if [ "$rmmod_rc" -ne 0 ]; then
            if [ "$rmmod_rc" -ne 124 ]; then
                restore_display_modules || echo "failed to restore display modules" >&2
                restore_saved_devices || echo "failed to restore all original device nodes" >&2
            fi
            exit 1
        fi
    fi
    if [ "$REMOVE_DISPLAY" -ne 0 ]; then
        stop_status=0
        sudo systemctl stop nvidia-persistenced 2>/dev/null || stop_status=$?
        H=$(holders)
        if [ -n "$H" ] || { [ "$stop_status" -ne 0 ] && [ "$PERSISTED" -ne 0 ]; }; then
            echo "cannot enter core teardown after display removal; restoring display modules" >&2
            [ -z "$H" ] || printf '%s\n' "$H" >&2
            restore_display_modules || echo "failed to restore display modules" >&2
            restore_saved_devices || echo "failed to restore all original device nodes" >&2
            restore_persistence
            exit 1
        fi
    fi
    # Recheck the live dependency set after display removal and holder scans.
    # Saved modules can already be absent on a retry; a late new dependency is
    # never permission to unbind the GPU while it still imports the core.
    if [ -e /sys/module/nvidia_rs_modeset ] || [ -e /sys/module/nvidia_rs_drm ]; then
        echo "refusing: a live display module remains before device teardown" >&2
        restore_display_modules || echo "failed to restore display modules" >&2
        apply_saved_aliases --bind || echo "failed to restore all original device aliases" >&2
        restore_persistence
        exit 1
    fi
    # Mounted aliases keep old inodes across reload. Preserve the exact set.
    if ! apply_saved_aliases --unbind; then
        echo "failed to unbind /dev/nvidia* node aliases; aborting reload" >&2
        restore_display_modules || echo "failed to restore display modules" >&2
        restore_saved_devices || echo "failed to restore all original device nodes" >&2
        restore_persistence
        exit 1
    fi
    # Prove ownership while the old dynamic caps major is still registered.
    # After unregistering it, an identical major may belong to another driver.
    caps_status=0
    caps_state unbind-caps "$NV_RS_DEV_RELOAD_BDF" || caps_status=$?
    # Completed receipts are durable before recovery begins. An interrupted or
    # malformed stream stays fenced and must never authorize default metadata.
    receipt_status=0
    CAPS_REMOVED=$(caps_state load "$NV_RS_DEV_RELOAD_BDF") || receipt_status=$?
    if [ "$receipt_status" -ne 0 ]; then
        echo "capability receipts are uncertain; preserving their recovery fence" >&2
        # An interrupted state process may still have a live cleanup child.
        # Ordinary refusals happen after its helper has returned; the display,
        # alias and service state can recover independently of fenced caps.
        [ "$caps_status" -lt 128 ] || exit "$caps_status"
        restore_display_modules || echo "failed to restore display modules" >&2
        apply_saved_aliases --bind || echo "failed to restore all original device aliases" >&2
        restore_persistence
        exit "$receipt_status"
    fi
    if [ "$caps_status" -ne 0 ]; then
        echo "failed to remove old capability device nodes; aborting reload" >&2
        restore_display_modules || echo "failed to restore display modules" >&2
        restore_saved_devices || echo "failed to restore all original device nodes" >&2
        restore_persistence
        exit "$caps_status"
    fi
    # Every PCI domain, not only 0000.
    for d in /sys/bus/pci/drivers/nvidia_rs/*:*:*.*; do
        [ -e "$d" ] || continue
        echo "${d##*/}" | sudo tee /sys/bus/pci/drivers/nvidia_rs/unbind >/dev/null &
        UNBIND=$!
        i=0
        while kill -0 "$UNBIND" 2>/dev/null && [ "$i" -lt 60 ]; do sleep 1; i=$((i + 1)); done
        if kill -0 "$UNBIND" 2>/dev/null; then
            echo "unbind of ${d##*/} has not returned after 60 s; not attempting rmmod or insmod."
            sudo journalctl -k --no-pager --since "$STAMP" | tail -20
            exit 1
        fi
        if ! wait "$UNBIND" || [ -e "$d" ]; then
            echo "unbind of ${d##*/} failed; restoring original display modules, nodes and persistence." >&2
            sudo journalctl -k --no-pager --since "$STAMP" | tail -20
            restore_display_modules || echo "failed to restore display modules" >&2
            restore_saved_devices || echo "failed to restore all original device nodes" >&2
            restore_persistence
            exit 1
        fi
    done
    rmmod_rc=0
    rmmod_wait nvidia_rs || rmmod_rc=$?
    if [ "$rmmod_rc" -ne 0 ]; then
        if [ "$rmmod_rc" -ne 124 ]; then
            restore_display_modules || echo "failed to restore display modules" >&2
            restore_saved_devices || echo "failed to restore all original device nodes" >&2
            restore_persistence
        fi
        exit 1
    fi
fi

load_status=0
core_loaded=0
if sudo insmod "$KO" "$@"; then
    core_loaded=1
else
    echo "insmod failed"
    sudo journalctl -k --no-pager --since "$STAMP" | tail -30
    load_status=1
fi
if [ "$load_status" -eq 0 ] && [ "$RELOAD_MODESET" -ne 0 ]; then
    # shellcheck disable=SC2086
    sudo insmod "$MODESET_KO" $MODESET_ARGS || { echo "insmod $MODESET_KO failed"; sudo journalctl -k --no-pager --since "$STAMP" | tail -30; load_status=1; }
fi
if [ "$load_status" -eq 0 ] && [ "$RELOAD_DRM" -ne 0 ]; then
    # shellcheck disable=SC2086
    sudo insmod "$DRM_KO" $DRM_ARGS || { echo "insmod $DRM_KO failed"; sudo journalctl -k --no-pager --since "$STAMP" | tail -30; load_status=1; }
fi
if [ -e /sys/module/nvidia_rs ]; then
    # A failed display-module load or udev settle can still leave healthy core
    # nodes. Restore everything available without hiding the original failure.
    sudo udevadm settle || load_status=1
    restore_saved_devices reload || load_status=1
fi
if [ "$load_status" -ne 0 ]; then
    # These post-load recovery steps have returned; the earlier unbind and
    # rmmod timeout paths exit before reaching here. Restart only if the
    # replacement core actually loaded, and keep the original journal/error.
    if [ "$core_loaded" -eq 1 ] && [ -e /sys/module/nvidia_rs ]; then
        restore_persistence
    fi
    exit 1
fi
sudo journalctl -k --no-pager --since "$STAMP" -g 'nvidia_rs' | grep -v 'TRACE' | tail -40
if [ -e /dev/nvidia-modeset ]; then
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm /dev/nvidia-modeset 2>&1
else
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm 2>&1
fi
sh tools/dev_health.sh post || exit "$?"
restore_persistence || exit 1
caps_state clear "$NV_RS_DEV_RELOAD_BDF"
