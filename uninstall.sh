#!/bin/bash
# Undo ./install.sh: unload nvdriver, remove its modules and the host configuration it
# wrote (modprobe.d, modules-load.d, udev rule, /dev/nvidia* bind-mount service, CDI patch).
#
# Left in place: /lib/firmware/nvidia/<ver>/gsp_*.bin (install.sh only copies those when
# missing, so they may belong to a stock driver package) and volta-forever (it has its own
# uninstaller). Set REMOVE_FIRMWARE=1 to also remove the extracted packs under
# /lib/firmware/nvidia-rs. Set UNLOAD=0 to leave the running modules loaded until the next boot.
set -euo pipefail

# The privileged steps below all call sudo, also when this runs as root.
if ! command -v sudo >/dev/null 2>&1; then
  echo "ERROR: uninstall.sh needs sudo, also when run as root. Install the sudo package first." >&2
  exit 2
fi

UNLOAD=${UNLOAD:-1}
REMOVE_FIRMWARE=${REMOVE_FIRMWARE:-0}

SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [ "${1:-}" = "--nv-rs-lifecycle-locked" ] && [ "$#" -eq 1 ]; then
  python3 "$SOURCE_DIR/tools/dev_reload_caps.py" check-lifecycle-lock
elif [ "$#" -eq 0 ]; then
  exec sudo -- python3 "$SOURCE_DIR/tools/dev_reload_caps.py" lifecycle uninstall \
    --set UNLOAD "$UNLOAD" --set REMOVE_FIRMWARE "$REMOVE_FIRMWARE"
else
  echo "Usage: ./uninstall.sh (set UNLOAD=0 or REMOVE_FIRMWARE=1 if needed)." >&2
  exit 2
fi

have_systemd() { command -v systemctl >/dev/null 2>&1; }

check_reload_recovery() {
  local source_dir helper
  source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || return 1
  helper="$source_dir/tools/bind_dev_nodes.sh"
  if [ ! -f "$helper" ]; then
    echo "ERROR: $helper is missing; restore the checkout's device-node helper and retry." >&2
    return 1
  fi
  sudo bash "$helper" --check-recovery
}

stock_provider_state() {
  local module state stock_uvm
  for module in nvidia nvidia_uvm; do
    if [ -d "/sys/module/$module" ] || [ -L "/sys/module/$module" ]; then
      if ! state=$(cat "/sys/module/$module/initstate") || [ "$state" != live ]; then
        echo "ERROR: $module is not live; device-node ownership is unconfirmed." >&2
        return 2
      fi
    fi
  done
  if [ -d /sys/bus/pci/drivers/nvidia ] || [ -d /sys/module/nvidia_drm ]; then
    return 0
  fi
  if [ -d /sys/module/nvidia_uvm ]; then
    if ! stock_uvm=$(awk '
      /^Character devices:/ { character=1; next }
      /^Block devices:/ { character=0 }
      character && $2 == "nvidia-uvm" { found=1 }
      END { print found ? 1 : 0 }
    ' /proc/devices); then
      echo "ERROR: cannot inspect the stock UVM registration." >&2
      return 2
    fi
    [ "$stock_uvm" = 0 ] || return 0
  fi
  return 1
}

# A device number is evidence for a conservative refusal/client scan, not
# authorization to unmount a path. Treat a failed inspection as uncertain.
possibly_private_gpu() {
  local alias_rdev candidate candidate_rdev device_key devname
  alias_rdev=$(stat -L --format='%t:%T' -- "$1") || return 0
  for candidate in /dev/nvidia-rs-rmapi-gpu[0-9]*; do
    [ ! -L "$candidate" ] && [ -c "$candidate" ] || continue
    candidate_rdev=$(stat --format='%t:%T' -- "$candidate") || return 0
    [ "$candidate_rdev" != "$alias_rdev" ] || return 0
  done
  # The original pathname can disappear while a custom device inode survives.
  # Consult the kernel's current registration, not just the /dev inventory.
  # A missing or NVIDIA registration is not evidence of an unrelated device.
  [[ "$alias_rdev" =~ ^[0-9a-fA-F]+:[0-9a-fA-F]+$ ]] || return 0
  printf -v device_key '%d:%d' "0x${alias_rdev%:*}" "0x${alias_rdev#*:}" || return 0
  devname=$(grep -m1 '^DEVNAME=' "/sys/dev/char/$device_key/uevent" 2>/dev/null) || return 0
  case "$devname" in
    DEVNAME=|DEVNAME=nvidia*) return 0 ;;
    DEVNAME=*) return 1 ;;
    *) return 0 ;;
  esac
}

# util-linux before 2.37 returned 1 for both errors and non-mounts.
alias_mount_state() {
  local rc message target
  if message=$(LC_ALL=C mountpoint --nofollow -- "$1" 2>/dev/null); then
    echo mounted
  else
    rc=$?
    if [ "$rc" -eq 32 ]; then
      echo unmounted
    # Require the legacy non-mount result and a successful independent lookup.
    # These aliases are direct children of /dev, so only /dev or / can contain them.
    elif [ "$rc" -eq 1 ] && [ "$message" = "$1 is not a mountpoint" ] &&
        [ -e "$1" ] && [ ! -L "$1" ] &&
        target=$(findmnt -nrf -o TARGET --target "$1" 2>/dev/null) &&
        { [ "$target" = /dev ] || [ "$target" = / ]; }; then
      echo unmounted
    else
      echo "ERROR: cannot inspect mount state at $1 (status $rc)." >&2
      return 1
    fi
  fi
}

# Manual aliases can outlive the installed helper and the original driver.
cleanup_manual_aliases() {
  local f source index mounted
  for f in /dev/nvidia[0-9]* /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset; do
    [ ! -L "$f" ] && [ -e "$f" ] || continue
    # This fallback also runs without an installed helper, so resolve its source here.
    case "${f##*/}" in
      nvidiactl) source=/dev/nvidia-rs-rmapi-ctl ;;
      nvidia-uvm) source=/dev/nvidia-rs-uvm ;;
      nvidia-modeset) source=/dev/nvidia-rs-modeset ;;
      nvidia*)
        index=${f#/dev/nvidia}
        if ! [[ "$index" =~ ^(0|[1-9][0-9]*)$ ]]; then
          # A custom numeric alias may be a real GPU bind mount. Never
          # unmount a user-defined path automatically; refuse possible nvdriver mounts.
          if [ -c "$f" ]; then
            if ! mounted=$(alias_mount_state "$f"); then
              return 1
            elif [ "$mounted" = mounted ] && possibly_private_gpu "$f"; then
              echo "ERROR: custom nvdriver mount or unverified device at $f; detach it before retrying." >&2
              return 1
            fi
          fi
          continue
        fi
        source="/dev/nvidia-rs-rmapi-gpu$index" ;;
    esac
    if ! mounted=$(alias_mount_state "$f"); then
      return 1
    fi
    if [ "$mounted" = mounted ]; then
      if [ -L "$source" ] || ! [ -c "$source" ] || ! [ -c "$f" ] ||
          [ ! "$source" -ef "$f" ]; then
        echo "WARN: preserving unrelated or unverified mount at $f." >&2
        return 1
      fi
      if ! sudo umount -- "$f" 2>/dev/null; then
        echo "ERROR: could not unmount verified alias $f." >&2
        echo "       Check GPU users with 'sudo fuser -v /dev/nvidia*', stop them, and retry." >&2
        return 1
      fi
      # A successful unmount can expose another (unverified) mount layer.
      if [ ! -e "$f" ] && [ ! -L "$f" ]; then
        continue
      fi
      if ! mounted=$(alias_mount_state "$f"); then
        return 1
      fi
      if [ "$mounted" = mounted ]; then
        echo "ERROR: $f is still mounted after verified unmount." >&2
        return 1
      fi
    fi
    # Remove regular-file placeholders created by bind_dev_nodes.sh (including
    # those already unmounted by nvdriver-devnodes.service); preserve real char
    # devices, non-empty files, symlinks, and anything still mounted.
    if [ -f "$f" ] && [ ! -c "$f" ] && [ ! -L "$f" ] && [ ! -s "$f" ]; then
      if ! mounted=$(alias_mount_state "$f"); then
        return 1
      elif [ "$mounted" = unmounted ]; then
        sudo rm -f -- "$f" || return 1
      else
        echo "ERROR: $f became mounted before placeholder cleanup." >&2
        return 1
      fi
    fi
  done
}

stock_aliases_unbound() {
  local node source mounted source_dev node_dev
  for node in /dev/nvidiactl /dev/nvidia-uvm /dev/nvidia-modeset /dev/nvidia[0-9]*; do
    [ -e "$node" ] || [ -L "$node" ] || continue
    mounted=$(alias_mount_state "$node") || return 1
    if [ "$mounted" = mounted ]; then
      echo "ERROR: $node is still mounted; cannot verify a never-bound stock-driver installation." >&2
      return 1
    fi
    case "${node##*/}" in
      nvidiactl) source=/dev/nvidia-rs-rmapi-ctl ;;
      nvidia-uvm) source=/dev/nvidia-rs-uvm ;;
      nvidia-modeset) source=/dev/nvidia-rs-modeset ;;
      nvidia[0-9]*) source="/dev/nvidia-rs-rmapi-gpu${node##*/nvidia}" ;;
    esac
    # Native character aliases and older symlinks need no bind mount. If an
    # alias addresses our source device, leave the ambiguous state for repair.
    if [ -c "$source" ] && [ -c "$node" ]; then
      source_dev=$(stat -Lc '%t:%T' "$source") || return 1
      node_dev=$(stat -Lc '%t:%T' "$node") || return 1
      if [ "$source_dev" = "$node_dev" ]; then
        echo "ERROR: $node still addresses $source; device-node cleanup is required." >&2
        return 1
      fi
    fi
  done
}

cleanup_dev_nodes() {
  local managed=0 load_state=not-found active_state source_dir helper stock_rc
  if [ -e /etc/systemd/system/nvdriver-devnodes.service ] ||
     [ -L /etc/systemd/system/nvdriver-devnodes.service ] ||
     [ -e /usr/local/sbin/nvdriver-bind-dev-nodes ] ||
     [ -L /usr/local/sbin/nvdriver-bind-dev-nodes ]; then
    managed=1
  fi
  if have_systemd; then
    if ! load_state=$(systemctl show --property=LoadState --value nvdriver-devnodes.service); then
      echo "ERROR: cannot inspect nvdriver-devnodes.service; device-node cleanup is unconfirmed." >&2
      return 1
    fi
    case "$load_state" in
      loaded|masked)
        managed=1
        ;;
      not-found) ;;
      *)
        echo "ERROR: nvdriver-devnodes.service has unexpected LoadState '$load_state'." >&2
        return 1
        ;;
    esac
  fi
  # Installation can write the unit/helper before discovering that stock
  # NVIDIA is still loaded. Verify that no alias was bound before undoing that
  # installation; its markers alone do not prove ownership of stock nodes.
  if stock_provider_state; then
    if [ "$load_state" != not-found ]; then
      if ! active_state=$(systemctl show --property=ActiveState --value nvdriver-devnodes.service); then
        echo "ERROR: cannot inspect nvdriver-devnodes.service activity." >&2
        return 1
      fi
      if [ "$active_state" != inactive ]; then
        echo "ERROR: stock NVIDIA is loaded and nvdriver-devnodes.service is '$active_state'; cleanup ownership is unconfirmed." >&2
        return 1
      fi
    fi
    stock_aliases_unbound || return 1
    # The verified inactive unit never needs ExecStop. An older installed
    # helper could otherwise delete stock capability nodes during rollback.
    return 0
  else
    stock_rc=$?
    [ "$stock_rc" -eq 1 ] || return "$stock_rc"
  fi
  if [ "$managed" -eq 0 ]; then
    # Without systemd, install.sh binds directly and installs neither marker.
    # While our core is loaded the helper can check the current caps provider.
    if [ ! -d /sys/module/nvidia_rs ]; then
      if ! cleanup_manual_aliases; then
        echo "ERROR: manual alias cleanup incomplete; resolve the preserved mounts before retrying uninstall. Driver modules and configuration have not been removed." >&2
        return 1
      fi
      return 0
    fi
  fi
  source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || return 1
  helper="$source_dir/tools/bind_dev_nodes.sh"
  if [ ! -f "$helper" ]; then
    echo "ERROR: $helper is missing; restore the checkout's device-node helper and retry." >&2
    return 1
  fi
  # The installed ExecStop can belong to an older, less strict helper. The
  # checkout's ownership checks must succeed before that code can run.
  sudo bash "$helper" --unbind || return 1
  if [ "$load_state" != not-found ]; then
    sudo systemctl stop nvdriver-devnodes.service || return 1
  fi
}

# The lifecycle supervisor remains locked through the final file removal.
# Check journals and older reload workers even on stock-driver/core-absent
# rollback paths before stopping services or removing recovery tools.
if ! check_reload_recovery; then
  echo "ABORT: reload recovery checks failed; uninstall stopped before service or device changes. Resolve the reported error and retry ./uninstall.sh." >&2
  exit 1
fi

stock_rm_live() {
  # lsmod also lists modules that have not completed initialization.
  local name state dev
  while read -r name _ _ _ state _; do
    [ "$name" = nvidia ] && [ "$state" = Live ] || continue
    for dev in /sys/bus/pci/drivers/nvidia/*:*:*.*; do
      [ ! -e "$dev" ] || return 0
    done
    return 1
  done < /proc/modules
  return 1
}

if [ "$UNLOAD" = "1" ]; then
  echo "== unload =="
  if have_systemd; then
    # Keep the daemon if it can serve stock GPUs or the module state is unknown.
    if module_list=$(lsmod) &&
        grep -q '^nvidia_rs ' <<<"$module_list" &&
        ! grep -q '^nvidia ' <<<"$module_list"; then
      sudo systemctl stop nvidia-persistenced 2>/dev/null || true
    fi
  fi
fi
# UNLOAD=0 skips module removal, but still must not delete a live cleanup unit
# or its helper before the device paths it manages have been retired.
if ! cleanup_dev_nodes; then
  echo "ABORT: device-node cleanup is incomplete; module files, helper and service unit are retained. Resolve the reported error and retry ./uninstall.sh." >&2
  exit 1
fi

if [ "$UNLOAD" = "1" ]; then
  for m in nvidia_rs_drm nvidia_rs_modeset nvidia_rs_peermem nvidia_rs_modeset_bridge nvidia_rs_uvm_bridge nvidia_rs nvidia_rs_dma_retention; do
    # A short-circuiting grep can give lsmod SIGPIPE under pipefail.
    module_list=$(lsmod)
    if grep -q "^$m " <<<"$module_list"; then
      if [ "$m" = nvidia_rs ]; then
        # fuser exits 1 both for "no clients" and for a scanner that cannot run, so prove it
        # works first: this shell holds /dev/null open, and a working fuser must see that.
        exec 9</dev/null
        if ! sudo fuser -s /dev/null 2>/dev/null; then
          echo "WARN: fuser is missing or cannot see open files, so open clients cannot be checked; $m stays loaded and its GPUs stay bound until the next boot (install psmisc and run ./uninstall.sh again)." >&2
          continue
        fi
        client_nodes=()
        custom_gpu_nodes=()
        for node in /dev/nvidia*; do
          # A custom character node can expose the same GPU with another
          # inode. Pass its actual path to fuser, even with stock RM live.
          case "${node##*/}" in
            nvidia[0-9]*)
              if ! [[ "${node#/dev/nvidia}" =~ ^(0|[1-9][0-9]*)$ ]]; then
                [ -c "$node" ] && possibly_private_gpu "$node" || continue
                custom_gpu_nodes+=("$node")
              fi ;;
          esac
          client_nodes+=("$node")
        done
        # Once stock is live and bound it owns the regular and control RM
        # ranges. Before then, nvdriver may own major 195 even with compat off.
        # Keep checking conventional UVM and modeset names in either case.
        if stock_rm_live &&
            read -r compat_major 2>/dev/null < /sys/module/nvidia_rs/parameters/compat_chardev_major &&
            [ "$compat_major" = N ]; then
          client_nodes=(/dev/nvidia-rs* /dev/nvidia-uvm* /dev/nvidia-modeset "${custom_gpu_nodes[@]}")
        fi
        # A process with a device node open is a real client: leave its GPUs bound.
        if [ "${#client_nodes[@]}" -gt 0 ] && sudo fuser -s "${client_nodes[@]}" 2>/dev/null; then
          echo "WARN: $m has open clients and stays loaded until the next boot (sudo fuser -v /dev/nvidia*)." >&2
          continue
        fi
        # GSP-RM and the runtime engines hold module references until the GPU
        # is removed; unbinding runs that teardown (docs/GPU_BRINGUP_GUIDE.md).
        unbound=()
        for d in /sys/bus/pci/drivers/nvidia_rs/*:*:*.*; do
          [ -e "$d" ] || continue
          if echo "${d##*/}" | sudo tee /sys/bus/pci/drivers/nvidia_rs/unbind >/dev/null; then
            unbound+=("${d##*/}")
          fi
        done
        unbound_plat=()
        for d in /sys/bus/platform/drivers/nvidia_rs_gv11b/*; do
          [ -e "$d" ] && [ -L "$d" ] || continue
          [ "${d##*/}" != "module" ] || continue
          if echo "${d##*/}" | sudo tee /sys/bus/platform/drivers/nvidia_rs_gv11b/unbind >/dev/null; then
            unbound_plat+=("${d##*/}")
          fi
        done
        # The check above and the unbind are separate steps, so a program can open a GPU node
        # between them; the unbind then removes that GPU under it. Name that loss.
        if [ $((${#unbound[@]} + ${#unbound_plat[@]})) -gt 0 ] && [ "${#client_nodes[@]}" -gt 0 ] && sudo fuser -s "${client_nodes[@]}" 2>/dev/null; then
          echo "WARN: a program opened a GPU node during uninstall and has lost its GPU (sudo fuser -v /dev/nvidia*); restart it after the module is reloaded." >&2
        fi
        if ! sudo rmmod "$m" 2>/dev/null; then
          echo "WARN: $m is in use and stays loaded until the next boot (sudo fuser -v /dev/nvidia*; cat /sys/module/$m/refcnt)." >&2
          # The module stays loaded, so it takes back the GPUs this run unbound.
          for bdf in ${unbound[@]+"${unbound[@]}"}; do
            echo "$bdf" | sudo tee /sys/bus/pci/drivers/nvidia_rs/bind >/dev/null ||
              echo "WARN: $bdf has no driver; rebind it with: echo $bdf | sudo tee /sys/bus/pci/drivers/nvidia_rs/bind" >&2
          done
          for pdev in ${unbound_plat[@]+"${unbound_plat[@]}"}; do
            echo "$pdev" | sudo tee /sys/bus/platform/drivers/nvidia_rs_gv11b/bind >/dev/null ||
              echo "WARN: $pdev has no driver; rebind it with: echo $pdev | sudo tee /sys/bus/platform/drivers/nvidia_rs_gv11b/bind" >&2
          done
        fi
        continue
      fi
      sudo rmmod "$m" 2>/dev/null || echo "WARN: $m is in use and stays loaded until the next boot (sudo fuser -v /dev/nvidia*; cat /sys/module/$m/refcnt)." >&2
    fi
  done
fi

echo "== remove modules =="
if command -v dkms >/dev/null 2>&1 && [ -n "$(dkms status -m nvdriver 2>/dev/null || true)" ]; then
  echo "WARN: nvdriver is registered with DKMS; leaving its modules to DKMS." >&2
  echo "      Remove them with: sudo dkms remove nvdriver/<version> --all" >&2
else
  for dir in /lib/modules/*/updates/nvdriver; do
    [ -d "$dir" ] || continue
    krel=${dir#/lib/modules/}
    krel=${krel%%/*}
    sudo rm -rf -- "$dir"
    sudo depmod -a "$krel"
    echo "removed $dir"
  done
fi

echo "== remove host configuration =="
for f in \
  /etc/modprobe.d/nvdriver.conf \
  /etc/modules-load.d/nvdriver.conf \
  /etc/udev/rules.d/70-nvdriver.rules \
  /usr/local/lib/udev/rules.d/62-nvdriver-dev.rules \
  /usr/local/sbin/nvdriver-bind-dev-nodes \
  /usr/local/sbin/nvdriver-cdi-patch \
  /etc/systemd/system/nvidia-cdi-refresh.service.d/10-nvdriver-dev-char.conf; do
  if [ -e "$f" ]; then
    sudo rm -f -- "$f"
    echo "removed $f"
  fi
done
sudo rmdir /etc/systemd/system/nvidia-cdi-refresh.service.d 2>/dev/null || true
if [ -e /etc/systemd/system/nvdriver-devnodes.service ]; then
  if have_systemd; then
    sudo systemctl disable nvdriver-devnodes.service 2>/dev/null || true
  fi
  sudo rm -f /etc/systemd/system/nvdriver-devnodes.service
  echo "removed /etc/systemd/system/nvdriver-devnodes.service"
fi
if have_systemd; then
  sudo systemctl daemon-reload 2>/dev/null || true
fi
if command -v udevadm >/dev/null 2>&1; then
  sudo udevadm control --reload-rules 2>/dev/null || true
fi

# No installation receipt records older tool contents. Remove only the fixed
# install.sh destinations that still match this checkout; keep changed tools
# and paths redirected by a user-owned link for explicit review.
same_real_path() {
  local resolved
  resolved=$(readlink -e -- "$1") && [ "$resolved" = "$1" ]
}

remove_copied_tool() {
  local source="$SOURCE_DIR/tools/$1" destination="$2"
  [ -e "$destination" ] || [ -L "$destination" ] || return 0
  if [ ! -f "$destination" ] || ! same_real_path "$destination" ||
     [ -L "$source" ] || [ ! -f "$source" ] || ! cmp -s -- "$source" "$destination"; then
    echo "WARN: preserving changed or unverified development tool: $destination" >&2
    return 0
  fi
  sudo rm -f -- "$destination" || return "$?"
  echo "removed $destination"
}

echo "== remove matching development tools =="
remove_copied_tool nvdriverctl /usr/local/bin/nvdriverctl
for script in dev_mode.sh dev_health.sh dev_reload.sh dev_reload_state.py bind_dev_nodes.sh; do
  remove_copied_tool "$script" "/usr/local/share/nvdriver/tools/$script"
done
for directory in /usr/local/share/nvdriver/tools /usr/local/share/nvdriver; do
  if [ -d "$directory" ] && same_real_path "$directory"; then
    sudo rmdir -- "$directory" 2>/dev/null || true
  fi
done

if [ "$REMOVE_FIRMWARE" = "1" ] && [ -d /lib/firmware/nvidia-rs ]; then
  sudo rm -rf /lib/firmware/nvidia-rs
  echo "removed /lib/firmware/nvidia-rs"
fi

echo "nvdriver uninstalled. The stock nvidia blacklist is gone; reinstall or re-enable your stock driver"
echo "package if you want it back, and rebuild the initramfs if your distribution keeps modprobe.d there."
