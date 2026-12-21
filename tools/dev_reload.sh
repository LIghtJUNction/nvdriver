#!/bin/sh
# Replaces the loaded nvidia_rs with a fresh build, without a reboot.
#
#   NV_RS_DEV_RELOAD_BDF=0000:01:00.0 sh tools/dev_reload.sh [--check] [path/to/nvidia_rs.ko] [extra module parameters...]
#   NV_RS_DEV_RELOAD_BDF=0000:01:00.0 sh tools/dev_reload.sh [--check] --unload-only
#
# NV_RS_DEV_RELOAD_BDF is required and names the only GPU this script may unbind; it also becomes
# pci_target. Nothing else is bound or reset. Extra parameters are passed to insmod as given
# (for example dyndbg=+p, which needs CONFIG_DYNAMIC_DEBUG).
#
# Needs development mode (tools/dev_mode.sh on): any process holding a node pins the module.
# For Ada, obtain firmware shutdown and DMA retirement confirmation before PCI unbind.
# runtime_engines defaults to 1 (modprobe.d is not read); pci_target is fixed
# to the selected BDF.
# Exit 3 is reserved for failed udev settling after replacement and device restoration.
# The recovery journal remains available; the post probe is not run.
# Exit 4 from the post health check means device nodes are missing, not a timeout.
# The recovery journal remains available; do not bypass its binding fences.
set -u
cd "$(dirname "$0")/.." || exit 2
# Opt-in: the reload unbinds a GPU from nvidia_rs, so it must be told which single device it may touch.
# On a multi-GPU or data-center host this script never runs unless that is set deliberately.
NV_RS_DEV_RELOAD_BDF=${NV_RS_DEV_RELOAD_BDF:-}
if ! printf '%s\n' "$NV_RS_DEV_RELOAD_BDF" | grep -qxE '[0-9a-f]{4,8}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]'; then
    echo "refusing: set NV_RS_DEV_RELOAD_BDF=<domain:bus:dev.fn> (the one GPU this reload may unbind)"
    exit 2
fi
# Reject a missing device before requesting privilege or starting a transaction.
[ -d "/sys/bus/pci/devices/$NV_RS_DEV_RELOAD_BDF" ] || { echo "refusing: PCI device $NV_RS_DEV_RELOAD_BDF does not exist" >&2; exit 2; }
# The root supervisor acquires the install/uninstall lifecycle lock first,
# then the recovery-journal lock, and passes both through every child command.
state() { python3 tools/dev_reload_state.py "$@"; }
if [ "${1:-}" = --nv-rs-locked ]; then
    shift
    state check-lock || exit "$?"
else
    exec sudo -n -- python3 tools/dev_reload_state.py run \
        "$NV_RS_DEV_RELOAD_BDF" "${NV_RS_CUDA_LIBDIR:-}" -- "$@"
fi
# Child commands can themselves return 3; never authorize capture replay
# on such an unrelated failure.
SETTLE_REPLAY_READY=0
trap 'rc=$?; if [ "$rc" -eq 3 ] && [ "$SETTLE_REPLAY_READY" -eq 0 ]; then exit 1; fi' 0
DRIVER=/sys/bus/pci/drivers/nvidia_rs
TARGET="$DRIVER/$NV_RS_DEV_RELOAD_BDF"

check_bindings() {
    for binding in "$DRIVER"/*:*:*.*; do
        [ -e "$binding" ] || continue
        [ "$binding" = "${1:-}" ] && continue
        echo "refusing: nvidia_rs is bound to $binding" >&2
        return 2
    done
    return 0
}

check_bindings "$TARGET" || exit "$?"
KO=kernel-open/nvidia_rs.ko
CHECK_ONLY=0
if [ "${1:-}" = "--check" ]; then
    CHECK_ONLY=1
    shift
fi
UNLOAD_ONLY=0
if [ "${1:-}" = "--unload-only" ]; then
    [ "$#" -eq 1 ] || { echo "--unload-only takes no other arguments" >&2; exit 2; }
    UNLOAD_ONLY=1
    shift
fi
# A leading name=value is a module parameter, not the module path.
case "${1:-}" in ""|*=*) ;; *) KO=$1; shift ;; esac
for arg do
    case "$arg" in
        pci_target=*|pci-target=*) echo "refusing: pci_target is set by NV_RS_DEV_RELOAD_BDF"; exit 2 ;;
    esac
done
set -- "pci_target=$NV_RS_DEV_RELOAD_BDF" runtime_engines=1 "$@"
STAMP=$(date '+%Y-%m-%d %H:%M:%S')

KO_DIR=$(dirname "$KO")
MODESET_KO="$KO_DIR/nvidia_rs_modeset.ko"
DRM_KO="$KO_DIR/nvidia_rs_drm.ko"
RELOAD_MODESET=0
RELOAD_DRM=0
MODESET_ARGS=""
DRM_ARGS=""
ALIASES=""
SAVED_UVM=""
PERSISTED=0
RECOVERY=0
CAPS_REMOVED=""
CAPS_PENDING=0
RECOVERY_DATA=$(state load "$NV_RS_DEV_RELOAD_BDF") || exit "$?"
if [ -n "$RECOVERY_DATA" ]; then
    # A fixed line protocol of validated flags, numbers and alias basenames.
    # This is data: neither the JSON journal nor this output is sourced/eval'd.
    {
        IFS= read -r RELOAD_MODESET
        IFS= read -r MODESET_ARGS
        IFS= read -r RELOAD_DRM
        IFS= read -r DRM_ARGS
        IFS= read -r ALIASES
        IFS= read -r SAVED_UVM
        IFS= read -r PERSISTED || { echo "refusing: incomplete recovery plan" >&2; exit 2; }
    } <<RECOVERY_PLAN
$RECOVERY_DATA
RECOVERY_PLAN
    RECOVERY=1
    CAPS_PENDING=$(state caps-pending "$NV_RS_DEV_RELOAD_BDF") || exit "$?"
    case "$CAPS_PENDING" in
        0) CAPS_REMOVED=$(state caps "$NV_RS_DEV_RELOAD_BDF" --check-directory) || exit "$?" ;;
        1) ;; # Only independent restoration may run; no receipts are exposed.
        *) echo "refusing: invalid capability recovery state" >&2; exit 2 ;;
    esac
    echo "Resuming the saved reload recovery plan for $NV_RS_DEV_RELOAD_BDF."
fi

if [ "$UNLOAD_ONLY" -eq 0 ] && [ "$CAPS_PENDING" -eq 0 ]; then
    [ -f "$KO" ] || { echo "missing $KO (make CONFIG_DEBUG_INFO_BTF_MODULES= modules)"; exit 2; }
    if [ "$(modinfo -F name "$KO")" != nvidia_rs ] ||
       ! vermagic=$(modinfo -F vermagic "$KO") ||
       [ "${vermagic%% *}" != "$(uname -r)" ]; then
        echo "refusing: $KO is not an nvidia_rs module for the running kernel"
        exit 2
    fi
fi

rollback_image() {
    image=$2
    if [ "$UNLOAD_ONLY" -ne 0 ] || [ "$CAPS_PENDING" -ne 0 ]; then
        # The installed CLI may have no build tree. kmod resolves compressed modules too.
        image=$(modinfo -n "$1" 2>/dev/null) || image=$2
    fi
    if [ ! -f "$image" ] || [ ! -r "$image" ] ||
       [ "$(modinfo -F name "$image")" != "$1" ] ||
       ! release=$(modinfo -F vermagic "$image") ||
       [ "${release%% *}" != "$(uname -r)" ]; then
        echo "refusing: no usable rollback image for $1 ($image)" >&2
        return 2
    fi
    printf '%s\n' "$image"
}

read_bool_param() {
    [ -e "$1" ] || return 0
    [ -r "$1" ] || return 2
    value=$(cat "$1") || return "$?"
    case "$value" in
        Y|y|1) echo 1 ;;
        N|n|0) echo 0 ;;
        *) echo "refusing: unreadable boolean module parameter $1" >&2; return 2 ;;
    esac
}

# Carry the live UVM sysfs compatibility setting either way (default on, opt-out =0). An
# explicit uvm_sysfs_compat=... argument overrides it and is not duplicated.
have_uvm_param=0
for a in "$@"; do
    case "$a" in uvm_sysfs_compat=*) have_uvm_param=1 ;; esac
done
# If a previous insertion failed there may be no live core to query. Prefer
# the original snapshot on retry, with explicit options still taking priority.
if [ -z "$SAVED_UVM" ] && [ "$have_uvm_param" = 0 ]; then
    SAVED_UVM=$(read_bool_param /sys/module/nvidia_rs/parameters/uvm_sysfs_compat) || exit "$?"
fi
if [ "$have_uvm_param" = 0 ] && [ -n "$SAVED_UVM" ]; then
    set -- "uvm_sysfs_compat=$SAVED_UVM" "$@"
fi

check_display_dependencies() {
    if { [ "$RELOAD_MODESET" -eq 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; } ||
       { [ "$RELOAD_DRM" -eq 0 ] && [ -e /sys/module/nvidia_rs_drm ]; }; then
        echo "refusing: a display module appeared outside the saved recovery plan" >&2
        return 2
    fi
}

if [ "$RECOVERY" -eq 0 ]; then
    if [ -e /sys/module/nvidia_rs_modeset ]; then
        RELOAD_MODESET=1
        for p in virtual_display modeset_sysfs_compat; do
            v=$(read_bool_param "/sys/module/nvidia_rs_modeset/parameters/$p") || exit "$?"
            [ -z "$v" ] || MODESET_ARGS="$MODESET_ARGS $p=$v"
        done
        if [ -e /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb ]; then
            v=$(cat /sys/module/nvidia_rs_modeset/parameters/max_alloc_mb) || exit "$?"
            case "$v" in ''|*[!0-9]*) echo "refusing: invalid max_alloc_mb" >&2; exit 2 ;; esac
            MODESET_ARGS="$MODESET_ARGS max_alloc_mb=$v"
        fi
    fi
    if [ -e /sys/module/nvidia_rs_drm ]; then
        RELOAD_DRM=1
        for p in modeset fbdev compat_drm_name; do
            v=$(read_bool_param "/sys/module/nvidia_rs_drm/parameters/$p") || exit "$?"
            [ -z "$v" ] || DRM_ARGS="$DRM_ARGS $p=$v"
        done
    fi
fi
check_display_dependencies || exit "$?"
# Paths are resolved from this invocation, never taken from journal contents.
NEED_ROLLBACK=1
if [ "$UNLOAD_ONLY" -ne 0 ] && [ ! -e /sys/module/nvidia_rs ] &&
   [ ! -e /sys/module/nvidia_rs_modeset ] && [ ! -e /sys/module/nvidia_rs_drm ]; then
    # An interrupted load can leave everything unloaded. Completing an explicit
    # unload-only request then needs no module image and cannot invoke rollback.
    NEED_ROLLBACK=0
fi
if [ "$NEED_ROLLBACK" -ne 0 ] && [ "$RELOAD_MODESET" -ne 0 ] &&
   { [ "$CAPS_PENDING" -eq 0 ] || [ ! -e /sys/module/nvidia_rs_modeset ]; }; then
    MODESET_KO=$(rollback_image nvidia_rs_modeset "$MODESET_KO") || {
        result=$?
        [ "$CAPS_PENDING" -ne 0 ] || exit "$result"
        # An empty image records this independent restoration failure; aliases
        # and persistence can still recover without exposing capability nodes.
    }
fi
if [ "$NEED_ROLLBACK" -ne 0 ] && [ "$RELOAD_DRM" -ne 0 ] &&
   { [ "$CAPS_PENDING" -eq 0 ] || [ ! -e /sys/module/nvidia_rs_drm ]; }; then
    DRM_KO=$(rollback_image nvidia_rs_drm "$DRM_KO") || {
        result=$?
        [ "$CAPS_PENDING" -ne 0 ] || exit "$result"
    }
fi

sh tools/dev_health.sh pre || { echo "health check failed: no reload attempted"; exit 1; }

holders() {
    sudo -n sh -s <<'HOLDERS'
    for p in /proc/[0-9]*; do
        [ -d "$p" ] || continue
        fds=$(ls -1 "$p/fd" 2>/dev/null) || {
            [ -d "$p" ] || continue
            printf 'cannot inspect device holders for live process %s\n' "${p#/proc/}" >&2
            exit 1
        }
        for fd in $fds; do
            target=$(readlink "$p/fd/$fd" 2>/dev/null) || {
                [ -L "$p/fd/$fd" ] || continue
                printf 'cannot inspect device holder %s/fd/%s\n' "$p" "$fd" >&2
                exit 1
            }
            case "$target" in
                */dev/nvidia-rs*|*/dev/nvidiactl*|*/dev/nvidia[0-9]*|*/dev/nvidia-uvm*|*/dev/nvidia-modeset*)
                    printf '  %s %s\n%s\n' "${p#/proc/}" "$(cat "$p/comm" 2>/dev/null)" "$target"
                    ;;
            esac
        done
    done
HOLDERS
}

module_step() (
    action=$1; shift
    sudo -n timeout --foreground -k 5 60 "$@"
    result=$?
    [ "$result" -eq 0 ] && return 0
    echo "$action failed (exit $result); stopping the reload." >&2
    sudo -n journalctl -k --no-pager --since "$STAMP" | tail -20
    return "$result"
)

unbind_saved_aliases() (
    [ -n "$ALIASES" ] || exit 0
    set -f
    # Names come from the validated original plan or current alias snapshot.
    # Keep positional arguments local so module parameters remain unchanged.
    # shellcheck disable=SC2086
    set -- $ALIASES
    sudo -n bash tools/bind_dev_nodes.sh --unbind --only "$@"
)

restore_removed_caps() (
    [ -n "$CAPS_REMOVED" ] || exit 0
    set -f
    # The helper emits metadata receipts for completed removals. Its restore
    # mode validates ownership, permissions and directory identity before use.
    # shellcheck disable=SC2086
    set -- $CAPS_REMOVED
    sudo -n bash tools/bind_dev_nodes.sh --restore-caps "$@"
)

restore_saved_devices() (
    restore_status=0
    if [ -n "$ALIASES" ]; then
        state restore-aliases "$NV_RS_DEV_RELOAD_BDF" || restore_status=$?
    fi
    # A capability error must not prevent recovery of unrelated aliases.
    set -f
    # Saved opaque receipts retain the original owner and restrictions even
    # after a prior invocation removed the core or a new major was registered.
    # shellcheck disable=SC2086
    set -- $CAPS_REMOVED
    sudo -n bash tools/bind_dev_nodes.sh --reconcile-caps --only-removed "$@" || restore_status=$?
    return "$restore_status"
)

restore_persistence() {
    [ "$PERSISTED" -ne 0 ] || return 0
    # Starting the daemon may open GPU nodes. Recheck passive safety on every
    # restoration path, including a rollback before any core replacement.
    sh tools/dev_health.sh pre || return "$?"
    if ! core_state=$(cat /sys/module/nvidia_rs/initstate 2>/dev/null) || [ "$core_state" != live ]; then
        echo "nvidia_rs is not live; keeping the recovery journal" >&2
        return 1
    fi
    sudo -n timeout --foreground -k 5 30 systemctl start nvidia-persistenced
}

restore_before_prepare() (
    rollback_status=0
    if [ "$RELOAD_MODESET" -ne 0 ] && [ ! -e /sys/module/nvidia_rs_modeset ]; then
        if [ -n "$MODESET_KO" ]; then
            # shellcheck disable=SC2086
            module_step "restore $MODESET_KO" insmod "$MODESET_KO" $MODESET_ARGS || rollback_status=$?
        else
            rollback_status=2
        fi
        case "$rollback_status" in 124|137) return "$rollback_status" ;; esac
    fi
    if [ "$rollback_status" -eq 0 ] && [ "$RELOAD_DRM" -ne 0 ] && [ ! -e /sys/module/nvidia_rs_drm ]; then
        if [ -n "$DRM_KO" ]; then
            # shellcheck disable=SC2086
            module_step "restore $DRM_KO" insmod "$DRM_KO" $DRM_ARGS || rollback_status=$?
        else
            rollback_status=2
        fi
        case "$rollback_status" in 124|137) return "$rollback_status" ;; esac
    fi
    if [ "${1:-}" = aliases ] && [ -n "$ALIASES" ]; then
        if ! state restore-aliases "$NV_RS_DEV_RELOAD_BDF"; then
            echo "failed to restore /dev/nvidia* node aliases" >&2
            rollback_status=1
        fi
    fi
    if [ "${2:-}" != no-caps ] && ! restore_removed_caps; then
        echo "failed to restore removed capability device nodes" >&2
        rollback_status=1
    fi
    if ! restore_persistence; then
        echo "failed to restart nvidia-persistenced" >&2
        rollback_status=1
    fi
    # A retry's initial binding may already differ from the original transaction.
    # Its plan remains necessary until the complete reload or explicit unload ends.
    if [ "$rollback_status" -eq 0 ] && [ "$RECOVERY" -eq 0 ] && [ "${2:-}" != no-caps ]; then
        if [ "$bound_at_start" -ne 0 ]; then
            [ -e "$TARGET" ] || rollback_status=1
        else
            [ ! -e "$TARGET" ] || rollback_status=1
        fi
        if [ -n "$prepare" ] && [ "$(cat "${prepare}_state" 2>/dev/null)" != open ]; then
            rollback_status=1
        fi
        if [ "$LOADED" -ne 0 ] && [ ! -e /sys/module/nvidia_rs ]; then
            rollback_status=1
        fi
        if [ "$rollback_status" -eq 0 ]; then
            state verify-restored "$NV_RS_DEV_RELOAD_BDF" &&
                state clear "$NV_RS_DEV_RELOAD_BDF" || rollback_status=$?
        fi
    fi
    return "$rollback_status"
)

LOADED=0
bound_at_start=0
prepare=
admission=open
if [ -e /sys/module/nvidia_rs ]; then
    LOADED=1
    if [ -e "$TARGET" ]; then
        bound_at_start=1
        ada_param=/sys/module/nvidia_rs/parameters/experimental_r620_ada
        ada=N
        if [ -e "$ada_param" ]; then
            ada=$(sudo -n cat "$ada_param") || exit "$?"
        fi
        device_id=$(cat "$TARGET/device") || exit "$?"
        attribute="$TARGET/prepare_reload"
        # Unified-runtime Ada does not expose the old experimental module parameter.
        case "$device_id" in 0x26??|0x27??|0x28??) ada=Y ;; esac
        if [ "$ada" = Y ] || [ -e "$attribute" ]; then
            if [ ! -e "$attribute" ]; then
                echo "refusing to unbind Ada: the loaded driver has no firmware shutdown gate" >&2
                exit 1
            fi
            prepare=$attribute
            admission=$(cat "${prepare}_state") || exit "$?"
            case "$admission" in
                open|frozen) ;;
                *) echo "refusing: unknown Ada reload admission state '$admission'" >&2; exit 1 ;;
            esac
        fi
    fi
    if [ "$CHECK_ONLY" -eq 1 ]; then
        H=$(holders) || exit "$?"
        if [ -n "$H" ]; then
            printf 'Processes with NVIDIA device nodes open:\n%s\n' "$H"
            exit 1
        fi
    fi
fi

if [ "$CAPS_PENDING" -eq 0 ] && [ "$LOADED" -eq 1 ] && [ "$bound_at_start" -ne 0 ]; then
    if [ "$admission" = frozen ]; then
        # A journal never substitutes for the live firmware shutdown gate.
        echo "Ada admission is frozen for $NV_RS_DEV_RELOAD_BDF; retrying the shutdown gate without opening a GPU node."
    else
        sh tools/dev_health.sh pre-unbind "$NV_RS_DEV_RELOAD_BDF" || exit "$?"
    fi
fi
service_state=$(systemctl show -p LoadState --value nvidia-persistenced) || exit "$?"
case "$service_state" in
    loaded|masked|not-found)
        # A removed or masked unit file can still have a running daemon.
        service_activity=$(systemctl show -p ActiveState --value nvidia-persistenced) || exit "$?"
        case "$service_activity" in
            active)
                [ "$service_state" = loaded ] || {
                    echo "refusing: the active persistence service is $service_state and cannot be restarted" >&2
                    exit 2
                }
                CURRENT_PERSISTED=1
                ;;
            inactive|failed) CURRENT_PERSISTED=0 ;;
            *) echo "refusing: persistence service state is not stable: $service_activity" >&2; exit 2 ;;
        esac
        ;;
    *) echo "refusing: cannot resolve persistence service load state: $service_state" >&2; exit 2 ;;
esac
# The supervisor holds both locks. Check source identity before teardown.
CURRENT_ALIASES=$(bash tools/bind_dev_nodes.sh --list-bound) || {
    echo "cannot snapshot device aliases; no reload attempted" >&2
    exit 1
}
if [ "$RECOVERY" -eq 0 ]; then
    PERSISTED=$CURRENT_PERSISTED
    ALIASES=$CURRENT_ALIASES
else
    if [ "$PERSISTED" -ne 0 ] && [ "$service_state" != loaded ]; then
        echo "refusing: the saved persistence service cannot be restored" >&2
        exit 2
    fi
    for alias in $CURRENT_ALIASES; do
        case " $ALIASES " in
            *" $alias "*) ;;
            *) echo "refusing: a device alias appeared outside the saved recovery plan" >&2; exit 2 ;;
        esac
    done
fi

# An orphaned modeset alias is recognizable, but a fresh reload cannot
# recreate it unless the standalone provider is part of the saved plan.
if [ "$RECOVERY" -eq 0 ] && [ "$RELOAD_MODESET" -eq 0 ]; then
    for alias in $ALIASES; do
        if [ "$alias" = nvidia-modeset ]; then
            echo "refusing: saved modeset alias has no planned provider" >&2
            exit 2
        fi
    done
fi

if [ "$CAPS_PENDING" -ne 0 ]; then
    echo "Capability cleanup was interrupted; keeping its receipts fenced and the recovery journal unchanged." >&2
    [ "$CHECK_ONLY" -eq 0 ] || exit 2
    # A fresh supervisor acquired both locks before this shell started. Every
    # inherited worker from the preceding attempt must have exited first.
    # Restore only against the still-bound, live, admitted original GPU.
    if [ "$LOADED" -eq 1 ] && [ "$bound_at_start" -ne 0 ] && [ -e "$TARGET" ] &&
       [ "$(cat /sys/module/nvidia_rs/initstate 2>/dev/null)" = live ] &&
       [ "$admission" = open ] &&
       { [ -z "$prepare" ] || [ "$(cat "${prepare}_state" 2>/dev/null)" = open ]; }; then
        restore_before_prepare aliases no-caps
    else
        echo "Independent recovery requires the original GPU still bound with a live core and open admission." >&2
    fi
    # Restoration cannot resolve missing capability metadata or authorize a
    # fresh teardown. A later explicit inspection must resolve that fence.
    exit 2
fi

if [ "$CHECK_ONLY" -eq 1 ]; then
    if [ "$UNLOAD_ONLY" -eq 0 ]; then
        printf 'Candidate %s matches kernel release %s.\n' "$KO" "${vermagic%% *}"
    fi
    printf 'Reload preflight passed for %s.\n' "$NV_RS_DEV_RELOAD_BDF"
    exit 0
fi

if [ "$RECOVERY" -eq 0 ]; then
    state create "$NV_RS_DEV_RELOAD_BDF" "$RELOAD_MODESET" "$MODESET_ARGS" \
        "$RELOAD_DRM" "$DRM_ARGS" "$ALIASES" "$PERSISTED" "$SAVED_UVM" || exit "$?"
else
    state check-service || exit "$?"
fi

if [ "$LOADED" -eq 1 ]; then
    service_state=$(systemctl show -p LoadState --value nvidia-persistenced) || exit "$?"
    if [ "$service_state" != not-found ]; then
        sudo -n timeout --foreground -k 5 30 systemctl stop nvidia-persistenced || exit "$?"
    fi
    H=$(holders) || {
        result=$?
        [ "$admission" != open ] || restore_before_prepare
        exit "$result"
    }
    if [ -n "$H" ]; then
        echo "these processes hold nvidia_rs nodes; close them first:"
        echo "$H"
        # Nothing was torn down yet: put the service back.
        [ "$admission" != open ] || restore_before_prepare
        exit 1
    fi
    # The saved flags describe recovery intent. Recheck live dependencies after
    # service/holder inspection, before the first device-node or PCI mutation.
    check_display_dependencies || {
        result=$?
        [ "$admission" != open ] || restore_before_prepare
        echo "Display dependencies changed; keeping the plan unless its original state was fully restored." >&2
        exit "$result"
    }
    # Use the still-live registration to remove only its matching capability
    # nodes. Once the major is unregistered, filenames cannot prove ownership.
    caps_status=0
    state unbind-caps "$NV_RS_DEV_RELOAD_BDF" || caps_status=$?
    # The state helper durably records completed receipts before returning.
    # An interrupted/invalid receipt stream remains fenced in the journal and
    # must not be treated as an empty set eligible for default reconstruction.
    CAPS_REMOVED=$(state caps "$NV_RS_DEV_RELOAD_BDF") || {
        result=$?
        # A settled helper may leave an uncertain receipt handoff. Restore
        # independent resources, but neither recreate caps nor clear its fence.
        # A killed state process may still have a live descendant holding the
        # lock, so do not start overlapping restoration in that case.
        if [ "$admission" = open ] && [ "$caps_status" -lt 128 ]; then
            restore_before_prepare aliases no-caps
        fi
        exit "$result"
    }
    if [ "$caps_status" -ne 0 ]; then
        [ "$admission" != open ] || restore_before_prepare
        exit "$caps_status"
    fi
    # Display modules must release their GPU state before the firmware shutdown gate.
    if [ "$RELOAD_DRM" -ne 0 ] && [ -e /sys/module/nvidia_rs_drm ]; then
        module_step 'rmmod nvidia_rs_drm' rmmod nvidia_rs_drm || {
            result=$?
            if [ "$admission" = open ] && [ "$result" -ne 124 ] && [ "$result" -ne 137 ]; then
                restore_before_prepare
            fi
            exit "$result"
        }
    fi
    if [ "$RELOAD_MODESET" -ne 0 ] && [ -e /sys/module/nvidia_rs_modeset ]; then
        module_step 'rmmod nvidia_rs_modeset' rmmod nvidia_rs_modeset || {
            modeset_error=$?
            if [ "$admission" = open ] && [ "$modeset_error" -ne 124 ] && [ "$modeset_error" -ne 137 ]; then
                restore_before_prepare
            fi
            exit "$modeset_error"
        }
    fi
    if [ -e /sys/module/nvidia_rs_modeset ] || [ -e /sys/module/nvidia_rs_drm ]; then
        echo "refusing: a live display dependency remains before firmware shutdown; keeping the recovery plan unless fully restored" >&2
        [ "$admission" != open ] || restore_before_prepare
        exit 2
    fi
    if [ -e "$TARGET" ] && [ -n "$prepare" ]; then
        # shellcheck disable=SC2016
        module_step "prepare Ada reload" sh -c 'printf "1\n" > "$1"' sh "$prepare" || {
            result=$?
            if [ "$admission" = open ] && [ "$result" -ne 124 ] && [ "$result" -ne 137 ] &&
               [ "$(cat "${prepare}_state" 2>/dev/null)" = open ]; then
                echo "Ada reload refused before shutdown. Restoring the stopped services and modules." >&2
                restore_before_prepare
            else
                echo "Ada shutdown is unconfirmed. The GPU is still bound; admission may be frozen." >&2
            fi
            exit "$result"
        }
        admission=frozen
    fi
    if [ "$bound_at_start" -eq 0 ] && [ -e "$TARGET" ]; then
        echo "refusing: $NV_RS_DEV_RELOAD_BDF bound during reload; it did not pass preflight" >&2
        restore_before_prepare
        exit 1
    fi
    # The standard-path aliases keep the old inodes across a reload; drop them now and rebind after insmod.
    unbind_saved_aliases || {
        result=$?
        echo "failed to unbind /dev/nvidia* node aliases; aborting reload" >&2
        if [ "$admission" = open ] && [ "$bound_at_start" -ne 0 ] && [ -e "$TARGET" ]; then
            restore_before_prepare aliases
        elif [ "$admission" = frozen ]; then
            echo "Ada shutdown was confirmed; the GPU is still bound with admission frozen." >&2
        fi
        exit "$result"
    }
    if [ -e "$TARGET" ]; then
        if [ "$bound_at_start" -eq 0 ]; then
            echo "refusing: $NV_RS_DEV_RELOAD_BDF bound during reload; it did not pass preflight" >&2
            restore_before_prepare aliases
            exit 1
        fi
        # A replacement binding could have reopened admission since prepare.
        if [ -n "$prepare" ] && [ "$(cat "${prepare}_state" 2>/dev/null)" != frozen ]; then
            echo "refusing: Ada shutdown gate no longer covers $NV_RS_DEV_RELOAD_BDF" >&2
            exit 1
        fi
        # The privileged shell receives the BDF and sysfs path as positional arguments.
        # shellcheck disable=SC2016
        module_step "unbind $NV_RS_DEV_RELOAD_BDF" sh -c 'printf "%s\n" "$1" > "$2"' \
            sh "$NV_RS_DEV_RELOAD_BDF" "$DRIVER/unbind" || {
                result=$?
                if [ "$admission" = frozen ] && [ -e "$TARGET" ]; then
                    echo "Ada shutdown was confirmed; the GPU is still bound with admission frozen." >&2
                elif [ "$result" -ne 124 ] && [ "$result" -ne 137 ] && [ -e "$TARGET" ]; then
                    restore_before_prepare aliases
                fi
                exit "$result"
            }
        if [ -e "$TARGET" ]; then
            echo "GPU is still bound" >&2
            if [ "$admission" = frozen ]; then
                echo "Ada shutdown was confirmed; admission remains frozen." >&2
            else
                restore_before_prepare aliases
            fi
            exit 1
        fi
    fi
    # Narrow the race with external bind/hotplug before driver-wide removal.
    check_bindings || exit "$?"
    module_step "rmmod nvidia_rs" rmmod nvidia_rs || exit "$?"
    [ -e /sys/module/nvidia_rs ] && { echo "nvidia_rs is still loaded"; exit 1; }
elif [ "$RECOVERY" -ne 0 ] || [ -n "$ALIASES" ]; then
    # The preceding invocation may have removed the core before its load failed.
    unbind_saved_aliases || exit "$?"
fi

if [ "$UNLOAD_ONLY" -ne 0 ]; then
    remaining=$(state aliases) || exit "$?"
    [ -z "$remaining" ] || { echo "device aliases remain mounted" >&2; exit 1; }
    state clear "$NV_RS_DEV_RELOAD_BDF" || exit "$?"
    exit 0
fi
module_step "insmod $KO" insmod "$KO" "$@" || exit "$?"
if [ "$RELOAD_MODESET" -ne 0 ]; then
    # shellcheck disable=SC2086
    module_step "insmod $MODESET_KO" insmod "$MODESET_KO" $MODESET_ARGS || {
        result=$?
        case "$result" in 124|137) ;; *) restore_saved_devices ;; esac
        exit "$result"
    }
fi
if [ "$RELOAD_DRM" -ne 0 ]; then
    # shellcheck disable=SC2086
    module_step "insmod $DRM_KO" insmod "$DRM_KO" $DRM_ARGS || {
        result=$?
        case "$result" in 124|137) ;; *) restore_saved_devices ;; esac
        exit "$result"
    }
fi
UDEV_FAILED=0
if ! sudo udevadm settle; then
    echo "udev settle failed" >&2
    UDEV_FAILED=1
fi
restore_saved_devices || exit "$?"
if [ "$UDEV_FAILED" -ne 0 ]; then
    # Do not start persistence or probe a GPU before device readiness.
    # Keep the original recovery plan for the next invocation.
    SETTLE_REPLAY_READY=1
    exit 3
fi
restore_persistence || exit "$?"
sudo journalctl -k --no-pager --since "$STAMP" -g 'nvidia_rs' | grep -v 'TRACE' | tail -40
if [ -e /dev/nvidia-modeset ]; then
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm /dev/nvidia-modeset 2>&1
else
    ls -l /dev/nvidiactl /dev/nvidia0 /dev/nvidia-uvm 2>&1
fi
sh tools/dev_health.sh post || exit "$?"
if [ "$PERSISTED" -ne 0 ]; then
    service_activity=$(systemctl show -p ActiveState --value nvidia-persistenced) || exit "$?"
    [ "$service_activity" = active ] || {
        echo "persistence service did not remain active; keeping the recovery journal" >&2
        exit 1
    }
fi
state clear "$NV_RS_DEV_RELOAD_BDF"
