# Maintenance review and validation receipt — 2026-12-06

Date: 2026-12-06, Asia/Taipei (UTC+08:00).

This receipt covers the named branch revisions and targeted local tests. It does not replace the earlier AD107 hardware reports or qualify an untested combination of the branches. The complete issue and PR inventory is in [the maintenance audit](https://github.com/LIghtJUNction/nvdriver/blob/d87f271874554575bcdf3e31589a601ec8f68515/docs/MAINTENANCE_AUDIT_2026-12-06.md).

## Revisions

| Purpose | Revision |
|---|---|
| Original upstream audit snapshot | c777e5cc67bce09b3146e8555eb8dbf4b58885d8 |
| Later upstream, merging #516 | 3e1bf7b8c845b1a97461c21bfd33d62ae6ce8a90 |
| Initial published fork/upstream sync | 85a5c13a212e7f169d5966ce7bdbbd42e0f89721 |
| Fork runtime/tool code integration | c8fbd0a1a948dea0aaa0b6b7d39ec0b95c7cae80 |
| #540 ABI correction | 08deabe7bfa4f63f99de1a3801c55819f6cf66f6 |
| #540 lifecycle correction | fc4889d55b15728aa97402fbc806c000ffebb62a |
| #540 latest upstream integration | e7011d9f43b59f1ab73436234b52c69edc23d779 |
| #494 tool corrections | c98bf1934aba0cc943c6249fda6e983e3c2190a4 |
| #494 aligned runtime fixtures | 2195745e7ccaf6fc3db8ed5b2afc0679105a616f |
| #632 first revision | 10ea31bc46b03beabf3dc6b142de071f72ac8f6c |
| #632 transactional Booter replacement | 2aa3b0fc0db52babc0d7034824a88d60e10b3b5d |

## Commands and observed results

The shared Cargo target was `/var/tmp/project-z-cargo-target`; validation batches acquired its `.project-z-cargo-owner.lock`. Kernel builds used the installed `7.3.6-arch1-1` headers. No module installation, driver rebind, reboot or live CUDA probe was performed in this maintenance run.

| Command | Source boundary | Result |
|---|---|---|
| `cargo test -p nv-rs-core uvm::va_space --lib` | Initial synchronized fork | 38 passed; 2 ignored because capture evidence is required |
| `sh tools/test_dma_bridge.sh` | Initial synchronized fork | 4,412 C checks and 54 Rust tests passed |
| `cargo test -p nv-rs-core rmapi::client --lib` | #540 ABI correction | 19 passed |
| `python3 tools/test_rmapi_retained_retry.py` | #540 lifecycle correction | 36 passed |
| `python3 tools/test_pm_runtime_admission.py` | #540 lifecycle correction | 18 passed |
| `python3 tools/test_nvdriver_failed_first_open.py kernel-open/nvidia/gpu_owner.c src/nvidia/kernel/ga10x.rs` | #540 lifecycle correction | 8 normal C + 7 EDU C + 6 Rust scenarios passed |
| `cargo test -p nv-rs-core pcie_bif --lib` | #540 latest upstream integration | 7 passed |
| `python3 tools/test_cuda_preflight.py` | #494 tool corrections | 18 passed |
| `python3 tools/test_cuda_replay_preflight.py` | #494 tool corrections | 33 passed |
| `python3 tools/test_prepare_r580_userspace_receipt.py` | #494 tool corrections | 4 passed |
| `python3 tests/offline/test_ioctl_capture.py` | #494 tool corrections | 10 passed |
| `python3 tools/test_ga10x_prepare_handler.py /tmp/nvdriver-runtime-rmapi-node.c` | #494 fixture with actual #540 fc4889d5 source extracted by git show | 44 passed |
| `python3 tools/test_ga10x_firmware_request.py src/nvidia/kernel/ga10x_gsp.rs src/nvidia/src/gpu/gsp_image.rs` | #632 transactional replacement | 14 passed, including 40 failure combinations |
| `cargo test -p nv-rs-core gpu::gsp_image --lib` | Initial #632 selection correction | 5 passed |
| `make -j2 modules` | #540 lifecycle correction | Passed, including the code-generation gate |
| `make -j2 modules` | #632 transactional replacement | Passed, including the code-generation gate |
| Targeted `sh -n` and `git diff --check` | The respective changes before commit | Passed |

The prepare/open fixture depends on #540's runtime changes; an isolated tools branch does not contain that production implementation. Its source argument was therefore an exact `git show` export, not a rewritten model.

## Regressions demonstrated before the fixes

The initial 12-case firmware-selection suite produced **2 passes and 10 failures** on the original upstream loader. The extended 14-case suite produced **11 passes and 3 failures** on #632's first revision, including the loss of the original cleanup Booters. All 14 passed after transactional replacement.

The capture/replay fixtures exercise the actual JSON parser and comparator. Covered failures include malformed second/third captures, invalid normalized fields, no parsed ioctl steps, publication errors, and recovery errors. Old baselines remain byte-identical after parsing failure. Caught rename failures restore already replaced files; unsuccessful rollback retains recovery copies. Multi-file publication is not crash-atomic.

The firmware fixture extracts actual Booter construction, DMA buffer ownership, parsing and signature patching. Its 40-case matrix spans two releases, patched/unpatched old images, heap failure, missing bundled images, and Load/Unload parsing, allocation, mapping and writing failures. It checks that the complete old pair, signature source and release remain usable for cleanup.

## Kernel code-generation observations

| Observation | #540 lifecycle correction | #632 transactional replacement |
|---|---:|---:|
| Overall gate | PASS | PASS |
| IBT gate enforced | true | true |
| Maximum fixed stack | 1,016 bytes | 984 bytes |
| Code relocation targets missing ENDBR | 0 | 0 |
| Unresolved code targets | 0 | 0 |
| Unsupported GOT relocation check | PASS | PASS |
| Rust object calls to memcpy/memset/memmove | none | none |

The builds retained target-feature and unused-code warnings, plus objtool warnings for long generated symbol names. These are passing gate results with warnings, not warning-free builds.

## Additional integration checks

The final runtime/tool integration preserves the fork's additional stock-capture tests and guest Rust build recipe. Fixed source blobs were compared before resolving overlapping branch changes; both parents were preserved and branch updates used expected-head checks.

The fallback environment executed 69 production-C lifecycle scenarios, 25 reload-shell fixture tests, 45 prepare/open scenarios including the original DMA-buf admission case, 18 preflight tests, 33 capture/replay tests, 4 userspace receipt tests, and 3 guest-build recipe tests using a recording compiler. The channel-work Rust fixture was retained with its current TSG extraction and generated 12 tests, but those Rust tests were not executed in the fallback environment. No full combined-tree kernel build was performed there.

## Review disposition and limits

[PR #632](https://github.com/nvdriver/nvdriver/pull/632) addresses the firmware-selection part of [#629](https://github.com/nvdriver/nvdriver/issues/629); an A400 auto-mode retest and the reported VRAM-capacity difference remain open. The old unload image is retained until both replacement images are ready, addressing [the first-revision review](https://github.com/nvdriver/nvdriver/pull/632#pullrequestreview-6206546026).

#540 still needs complete admission checks for RM operations through existing descriptors during removal, persistent recovery across separate reload invocations, and exact UVM channel-stop error propagation. The source-level fix for #628 still lacks the repository-required closed-binary REA evidence. See the audit for each issue's acceptance conditions.

Offline host fixtures simulate OS, hardware and scheduling boundaries. They do not prove real concurrent kernel execution, stopped physical DMA, successful GPU reload, PM behavior or new CUDA results. The tests above validate their specified revisions and the stated host fixtures. A final kernel rebuild of the combined fork tree is not included in this receipt.

### Firmware merge deferred

#632 remains separate from fork master. The runtime branch's fallible DMA cleanup contract requires staged Booter descriptors to survive a failed unmap/release. A direct merge can drop the temporary Hs heap while a C DMA-context slot remains allocated; normal close then returns EBUSY and the current GA10x retry path cannot reconstruct the discarded Rust descriptor. This is a source-confirmed conditional retention problem, without hardware reproduction or a use-after-free claim. Staging-retirement ownership and fault-injection coverage must be added before integrating the two branches.

The final development-session state and restoration of its pre-existing local edits could not be checked after that connection became unavailable. GitHub branch publication and the tests recorded here remain independently verifiable.
