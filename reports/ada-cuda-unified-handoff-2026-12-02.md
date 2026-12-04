# Unified Ada CUDA and reload handoff — 2026-12-02

## Current result

The unified-runtime candidate now rejects an unsupported R620 client ABI and
implements a retryable shutdown-before-unbind gate. **The earlier AD107
`cuCtxCreate_v2` hang is not proven fixed.** Hardware acceptance is blocked by
the old module already stuck in `going` during this boot. The source fixes cannot
replace or repair that module in place.

Work stayed on `master` at `7853379`, in
`/home/lightjunction/Documents/GITHUB/nvdriver`. Existing edits and
`stash@{0}` (`3738986`) were preserved. No commit, push, reset, force unload,
PCI reset, rebind or host reboot was performed in this takeover.

## Evidence boundaries

The previous failing capture came from the fork runtime at `6746de7` with R620
userspace. The current unified `ga10x` runtime uses the R580 object layout and
580.178.04 firmware. A configuration mismatch in the new candidate is therefore
a separate finding; it is not a demonstrated cause of the old hang.

The old capture contains 330 ioctl records and ends in repeated interrupt-service
requests while several GR channels remain at GET/PUT 0/1. Its UVM request capture
was limited to the first 512 bytes, which omitted the status at offset 9260.
Those observations do not identify the completion that CUDA was awaiting.
Earlier runtime results and hashes remain under the historical sections of
[HANDOFF.md](../HANDOFF.md).

## Implemented changes and their purpose

| Change | Resulting behavior | Main source or evidence |
| --- | --- | --- |
| Reload helper attribute check | Checks the actual attribute path before running prepare. Failed health, missing gate, holders, timeout or prepare failure prevents the unbind step. | [dev_reload.sh](../tools/dev_reload.sh), [six shell tests](../tools/test_dev_reload_gate.py) |
| Saved shutdown phases | Sends unload once, waits again for the same sequence after timeout, latches firmware rejection, and advances through suspend, stop and DMA retirement only on success. | [gsp_shutdown.rs](../src/nvidia/src/gpu/gsp_shutdown.rs), [GSP integration](../src/nvidia/kernel/ga10x_gsp.rs) |
| DMA and owner retention | Tracks backing ownership separately from mapping. A release failure preserves its descriptor; retries do not unmap twice. Failed partial boot, IRQ stop, GSP stop and later teardown retain the runtime slot. | [GSP DMA](../src/nvidia/kernel/ga10x_gsp.rs), [runtime](../src/nvidia/kernel/ga10x.rs), [IRQ](../src/nvidia/kernel/ga10x_events.rs) |
| Prepare admission control | Supported Ada devices reject open users, in-progress starts and external DMA holders. Both open lock windows check the frozen state. Preparation executes synchronously under the RM node mutex in this unified runtime. | [rmapi_node.c](../kernel-open/nvidia/rmapi_node.c), [34 production-C scenarios](../tools/test_ga10x_prepare_handler.py) |
| External DMA holders | Bottom-level DMA-BUF and P2P entry points reserve the GPU for the entire exported lifetime. All checked allocation-failure paths release that reservation once. P2P uses a private wrapper without changing the public struct layout. | [dmabuf_p2p.c](../kernel-open/nvidia/dmabuf_p2p.c) |
| Remove error propagation | A failed node teardown prevents the PCI callback from continuing to `gpu_owner_remove`. This retains internal ownership; Linux's void PCI remove callback cannot undo an unbind that has already started. | [pci_driver.c](../kernel-open/nvidia/pci_driver.c) |
| Client and replay compatibility | Unified GSP boot requires R580 client configuration before allocating DMA or accessing GPU registers. Replay also requires an explicit stock R580 golden, checked by its metadata. Outputs use `ours-580` / `baseline-580`. | [ABI guard](../kernel-open/nvidia/rmapi_node.c), [replay preflight](../tools/ioctl_capture/replay_live.sh), [nine tests](../tools/test_cuda_replay_preflight.py) |

Actual safe hot reload must enter through `dev_reload.sh`. A direct sysfs unbind
bypasses the before-unbind guarantee; failed cleanup can retain resources but
cannot restore the PCI binding.

The firmware checks use exact 580.178.04 REA MCP evidence. FWSEC-SB requires the
three documented register checks after successful HS execution, not an assumed
zero mailbox. The strict prepare policy deliberately retains resources when
confirmation is missing. See the [evidence packet](ga10x-unload-580-rea/README.md)
for original behavior, artifact hashes and the distinction between static
observation and local policy.

## Audit of the five earlier CUDA changes

| Item | Current unified implementation | Remaining evidence or defect |
| --- | --- | --- |
| ChID writeback | R580 channel parameters are `0x170` bytes and use ChID offset `0x84`; the old R620 patch used `0x8c`. The ABI guard blocks mixing those contracts. | Current-candidate AD107 context creation still needs a matched R580 replay. |
| Context-share subctxId | Calls `select_veid(used, limit, flags, requested)` and records occupancy after firmware accepts the allocation. | Hardware allocation/free/reuse needs current-candidate verification. |
| DMA address | Error notifiers use `nv_rs_rmapi_os_page_dma`; GSP buffers use the returned DMA mapping address. | Nonidentity IOVA use on the real AD107 remains unverified. |
| Work-submit timestamp | Uses PTIMER, writes notifier data, then publishes the final status field after a release fence. | Both `nv_rs_rmapi_os_kernel_write` results are still ignored. A write failure must not be reported as a completed notification; this was not changed here. |
| STOP before UVM unmap | STOP uses the one-byte immediate argument and only invokes GR EVICT after success. | The upper `stop_channel_context` void path still discards the returned status with `.is_some()`. End-to-end mapping retention on stop failure remains incomplete. |

Audit sources: [ga10x_objects.rs](../src/nvidia/kernel/ga10x_objects.rs),
[gsp_route.rs](../src/nvidia/kernel/gsp_route.rs),
[rmapi_node.rs](../src/nvidia/kernel/rmapi_node.rs).
The last two error-propagation gaps are concrete source findings, but neither
has been established as the cause of the old CUDA timeout. POST_EVENT decoding
also does not yet demonstrate complete OS-event delivery and user wakeup.

## Validation receipt

Verified at **2026-12-02T20:05:16 +08:00**. Full native job
`06445d3f7be3e0ca0ff17ff89f85e36d-d1` exited **0**, without timeout or executor memory termination.

| Gate | Verified result |
| --- | --- |
| Full script | **35 PASS, 0 FAIL, 2 optional SKIP** |
| Workspace Rust tests | **1007 passed, 0 failed**, including eight shutdown-state cases |
| Focused source-driven scenarios | **6** reload helper, **9** replay preflight, **6** production DMA, **34** production C prepare/open/holder cases |
| Production module static checks | All configured checks passed; largest conservative function stack **1000 bytes** against the 1024-byte limit |
| EDU guest object | Nine checks passed; largest conservative function stack **984 bytes**; target-kernel IBT flags, return thunks and indirect-branch checks passed |
| QEMU EDU | Ordinary and IOMMU guests passed, each with MSI and INTx; no NVIDIA GPU passed through |
| Production control module | Isolated guest checks and unload passed (`live` step used `NV_RS_LIVE_CONTROL_GUEST=1`) |
| Physical AD107 | **Blocked; not tested** |

Optional skips were `test_native_compute` (configured open-gpu-doc compute
headers absent) and `gsp_620_headers` (configured R620 source tree absent).
They are not counted as passes. The source/doc whitespace check is clean;
unaltered serial transcripts retain the kernel's own trailing spaces.

Production module SHA-256:
`c91ab2169593218deee51a73101afbe9215bb6d77067278608ad795e6bc92284`.

EDU module SHA-256:
`98d780a96ef752e79bc137c287c26ff2b2b673ac991a38c475607d7aebe90f2c`.

The [machine-readable receipt](ada-cuda-unified-validation-2026-12-02.json)
contains the complete step list, test scopes, guest input hashes and host blocker.
Final logs are `target/unified-reload-validate-all.log` and
`target/validate-logs/`.

The first full run exited 1 because the EDU guest link did not retain the two
new Rust exports and lacked its no-Ada GSP-enabled stub. Production compilation,
codegen checks, 1007 Rust tests and the isolated production control-module guest
passed in that run. The guest fixture was corrected; the original failure is
preserved in `target/unified-reload-validate-all-first-failed.log` and
`target/validate-logs-unified-first-guest-link-failure/`. The second full run exposed missing target-kernel IBT flags in the legacy EDU
build, triggering a control-protection exception inside the isolated guest.
The guest now inherits production flags through
[guest_rust.mk](../tools/vm/guest_rust.mk); the verifier records the actual compiler
and flags, and checks the linked Rust object's return and indirect-branch
instructions. Both IBT-enabled QEMU modes subsequently passed. The second failure,
including raw serial logs, is preserved under
`target/validate-logs-unified-second-guest-ibt-failure/`. The earlier validation
process PID 519524 supplied no complete receipt and is not counted as a pass.

Run the full gate in an isolated guest, never on the unhealthy host:

```sh
NV_RS_LIVE_CONTROL_GUEST=1 RUST_TEST_THREADS=1 CARGO_BUILD_JOBS=1 \
CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 \
CARGO_TARGET_DIR=target/validate-cargo bash tools/validate_all.sh
```

The single build job and disabled Cargo debug information keep the test build
within the executor's process-group memory limit. A previous test compilation
was terminated at that limit; its incomplete run was not reused as a pass.

## Hardware blocker and next acceptance

The health gate reports PID 325650 (`rmmod`) in D state and `nvidia_rs` in
`going`. GPU `0000:01:00.0` has no bound driver. Boot ID:
`a1603f3d-beac-4aa6-8a35-b8a77f216615`. Current work is limited to read-only
diagnosis, offline checks and QEMU without GPU passthrough. No recovery requiring
a reboot or forced kernel/device action is authorized by this task.

Once a later healthy, authorized session is available:

1. Verify identity, boot ID, module state, exclusive ownership and
   `sh tools/dev_health.sh pre`. Reconcile the previous operation instead of
   replaying any command with an unknown outcome.
2. Use the validated current module, `rm_api=580`, compatible R580 userspace
   and a matching stock R580 capture. Preserve all R620 historical baselines.
3. Validate successful `prepare_reload`, timeout followed by retry, and firmware
   rejection before permitting unbind. Check resource retention as well as status.
4. Run the staged NVML/CUDA replay with explicit `NV_RS_REPLAY_GOLDEN`, capture
   the full UVM status and correlated kernel logs, and stop at the first timeout.
   A successful `cuCtxCreate_v2` followed by cleanup is still a required result.
5. Close STOP/UVM error propagation and notifier-write reporting using the exact
   original contracts, then verify actual event delivery if the replay still waits.

## Resume identity

The verified control session was
`5c418b9ec4280ffb982048d5a3dc35e22ae0ce62d19d447ba319b200a0192069`;
the live client ID matched it at this observation. No stable device ID was
advertised, so it remains unknown. No worker pool is linked. After reconnect,
refresh the authorized list and schemas, verify this exact workspace/session,
then privately rejoin and bind. Participant tokens are not stored in the repo.
