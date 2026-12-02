# R580 Ada transition plan — 2026-12-02

Status: explicitly approved by the human operator. Both system files have been applied
and read back successfully; awaiting the user-performed reboot. No GPU operation or
automatic reboot has been performed. Application receipt:
[target/r580-transition/apply-run.json](../target/r580-transition/apply-run.json).
Updated: 2026-12-03T00:01:53.322595+08:00.

## Purpose and verified inputs

The loaded R620 module has no `prepare_reload` attribute. Rebooting into a temporary
configuration with no NVIDIA PCI ownership avoids trying to unload its live GPU runtime.
The current desktop uses i915. The current kernel is `7.3.6-arch1-1`.

The final candidate gate passed 39 checks, 0 failed, 2 optional skipped, with 1007 Rust tests
passing, 124 marked ignored, and the isolated guests passing. Candidate SHA-256:
`72092c6e11e2b06bf847f204f6ff740b0c2831d10a3b2bc41695e269c136b778`.
See [readiness receipt](ada-cuda-r580-readiness-2026-12-02.json).

Original 580.178.04 modules were built together from verified NVIDIA source packaging,
without source compatibility patches:

| Module | SHA-256 |
| --- | --- |
| `target/r580-stock-build/580.178.04/source/nvidia.ko` | `365e28c5bfb3235acf8a466e35a4bcbd3529ba2cc2c7184a186499b36e783762` |
| `target/r580-stock-build/580.178.04/source/nvidia-uvm.ko` | `8db798d0d43f410ef44eb626353360be4b4a8bd0b2695ed74c840edddc8ade69` |

Both report version 580.178.04 and the running kernel's vermagic. The GA10x firmware is
staged at `target/r580-stock/580.178.04/firmware/nvidia/580.178.04/gsp_ga10x.bin`,
SHA-256 `3b89a63f2e7a0b496113d6e727564e902456fd81017b21d35d3eaba76b24dab2`.
The matched userspace and paired `nvidia-smi` are in `target/r580-userspace/580.178.04`.

## Approved system changes (applied)

The following new file is installed as `/etc/modprobe.d/nvdriver.conf`:

```conf
# Temporary neutral boot for nvdriver R580 validation.
# Remove this override to restore vendor options on a later boot.
options nvidia_rs pci_target="" runtime_engines=0
```

The same-named /etc file takes precedence over `/usr/lib/modprobe.d/nvdriver.conf`.
The original vendor file and installed modules remain the fallback. The currently loaded
module does not change when this file is written.

Also copy the verified GA10x firmware to
`/usr/lib/firmware/nvidia/580.178.04/gsp_ga10x.bin` with root ownership and mode 0644.
Refuse any existing destination with different content. This makes the same firmware
available to the original and candidate drivers.

The user saves their work and performs the reboot. No agent reboot is part of this plan.
The existing Limine/UKI entry is retained. The inspected UKI contains the old vendor options
but no nvidia_rs module; loading the module from the real root uses the new /etc override.
Recheck that inventory and the merged modprobe dry run immediately before applying.

## Resume checks and original control capture

Reconnect using trusted same-project routing and verify this workspace, kernel and a new
boot ID. Before GPU work, require no NVIDIA driver bound to `0000:01:00.0`. If nvidia_rs
is loaded, require an empty `pci_target`, `runtime_engines=N`, Live module state, and no
GPU owner/runtime or unexpected D-state task. A failed check stops this procedure.

Use the existing development health/holder checks and bounded unload-only path to remove
the now-unbound custom module. The installed `nvidia` and `nvidia_uvm` are verified
sysfs-presence markers with no hardware access; remove those markers before inserting
original modules with the same names. Stop on any failure or timeout. After the unbound
custom module is removed, drain pending udev remove events with a bounded settle before
checking paths or starting the original driver. The unload-only script exits immediately
after rmmod and does not perform this settle itself.

Load the two verified original modules by explicit file path. Run the paired original
580 tool and the existing CUDA workload under the capture wrapper's 30-second deadline,
one workload at a time: `nvidia-smi-L`, `nvidia-smi`, then `cuda-basic`.
Use `NV_CAPTURE_UVM_ABI=580`, `NV_CAPTURE_LIBRARY_PATH` pointing at the isolated
directory, and `CAPTURE_SUDO='sudo -n'`. Retain output, statuses and raw captures.
Only successful original captures may produce `captures/golden/stock-580.178.04.json`.
Historical 620 data remains unchanged.

## Candidate acceptance

After successful original capture and confirmed normal cleanup, stop persistenced and
unload original modules with no clients present. Drain pending udev events with a bounded
settle. Inspect the exact standard paths /dev/nvidiactl, /dev/nvidia0, /dev/nvidia-uvm and
/dev/nvidia-uvm-tools, including mount status and device identity. Remove only confirmed
stale original-driver paths after both original modules are absent; stop on an unexpected
owner, mount or file type.

The installed /etc/udev/rules.d/61-nvdriver.rules takes precedence over the same-named
/usr/lib rule. Its UVM entry creates a symlink only when the destination is available; it
does not replace a stale original-driver UVM node. Clearing verified remnants before
candidate insertion allows the existing rules to create all three standard aliases.
The candidate load path in dev_reload.sh performs udevadm settle before its post check.

Restore the verified presence-marker modules by explicit path, then load the
validated candidate for BDF `0000:01:00.0` with `rm_api=580 gsp_abi=580`.
Use `NV_RS_CUDA_LIBDIR` for both `dev_reload.sh` health checks and replay, so sudo
does not select system R620 libraries. Record the final aliases, device identities and
root-only development permissions. Do not invoke bind_dev_nodes.sh --bind after restoring
the markers: that helper treats any /sys/module/nvidia presence as a stock driver, while
this transition uses the installed udev symlinks. No udev rule change is needed.

Require loaded/candidate GNU build ID and srcversion matches, exact 580 libraries, the
new genuine golden, and the health gate. Run the bounded context-create/copy/destroy
workloads and compare their transcripts. Any timeout, D-state workload, missing/failed
shutdown acknowledgement or non-Live module ends GPU work for that boot. Preserve the
failure evidence; no forced removal, reset or rescan is part of this procedure.

## Recovery and scope

Removing only the newly created `/etc/modprobe.d/nvdriver.conf`, after confirming that it
still has this plan's exact content, restores the vendor settings on a later user-performed
boot. It does not hot-replace a running module. No installed module or system userspace
library is replaced by this plan. Reconnect after any restart and inspect actual state
before continuing; never replay an unknown load/unload outcome.

`docs/REPLAY_TESTING.md` requires an explicit yes for original-driver switching and
re-recording. Approval of this plan covers the two file changes and the subsequent bounded
original/candidate comparison after the user's reboot; it does not grant voluntary agent
offline permission.

## Evidence

- [Final full gate](../target/cuda-r580-readiness-run.json) and
  [log](../target/cuda-r580-readiness-validate-all.log).
- [Original module build](../target/r580-stock-source-build-run.json).
- [Verified firmware transfer](../target/r580-stock-range-run.json).
- [Old-module neutral-target semantics](../target/r580-neutral-plan-preflight.json).
- [Actual module loading path and marker identity](../target/r580-neutral-loading-path.json).
- [Boot configuration inventory](../target/r580-boot-plan-inventory.json).
- [Device-node rules and procedure review](../target/r580-transition/node-rule-inventory.json).
- Linux [charp parameter implementation](https://github.com/torvalds/linux/blob/master/kernel/params.c)
  and [argument parser](https://github.com/torvalds/linux/blob/master/lib/cmdline.c).
