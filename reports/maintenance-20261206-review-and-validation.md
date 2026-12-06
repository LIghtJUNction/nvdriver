# Maintenance review and validation receipt — 2026-12-06

Date: 2026-12-06, Asia/Taipei (UTC+08:00).

This receipt covers the named branch revisions and targeted local tests. It does not replace the earlier AD107 hardware reports or qualify an untested combination of the branches. The complete issue and PR inventory is in [the maintenance audit](https://github.com/LIghtJUNction/nvdriver/blob/c600c0f5fefc17432d9b9c8c2d5d9366f58771b2/docs/MAINTENANCE_AUDIT_2026-12-06.md).

## Revisions

| Purpose | Revision |
|---|---|
| Original upstream audit snapshot | c777e5cc67bce09b3146e8555eb8dbf4b58885d8 |
| Later upstream, merging #516 | 3e1bf7b8c845b1a97461c21bfd33d62ae6ce8a90 |
| Initial published fork/upstream sync | 85a5c13a212e7f169d5966ce7bdbbd42e0f89721 |
| Fork runtime/tool code integration | c8fbd0a1a948dea0aaa0b6b7d39ec0b95c7cae80 |
| #540 ABI correction | 08deabe7bfa4f63f99de1a3801c55819f6cf66f6 |
| #540 lifecycle correction | fc4889d55b15728aa97402fbc806c000ffebb62a |
| #540 integration of #516 | e7011d9f43b59f1ab73436234b52c69edc23d779 |
| #494 tool corrections | c98bf1934aba0cc943c6249fda6e983e3c2190a4 |
| #494 aligned runtime fixtures | 2195745e7ccaf6fc3db8ed5b2afc0679105a616f |
| #540 obsolete linker-root correction | a200bf00cfd480dbfb1d1dd1ebd6d4aa28848c84 |
| #494 guest batch-export correction | 1993bc41b3947fbae3cc4d583ca222a90f7fc235 |
| Integrated production module build | 9398478c9833bbcda2cdd6b08eb1cee656f24d56 |
| Integrated EDU guest build | 2bb26e79e9570f2d824b276db5223e5cc9dbef08 |
| #632 first revision | 10ea31bc46b03beabf3dc6b142de071f72ac8f6c |
| #632 transactional Booter replacement | 2aa3b0fc0db52babc0d7034824a88d60e10b3b5d |

## Commands and observed results

The shared Cargo target was `/var/tmp/project-z-cargo-target`; validation batches acquired its `.project-z-cargo-owner.lock`. Kernel builds used the installed `7.3.6-arch1-1` headers. No module was installed or reloaded on the development host, and no physical GPU rebind, reset, reboot or live CUDA probe was performed. The EDU tests load and unload their test module only inside disposable QEMU guests.

| Command | Source boundary | Result |
|---|---|---|
| `cargo test -p nv-rs-core uvm::va_space --lib` | Initial synchronized fork | 38 passed; 2 ignored because capture evidence is required |
| `sh tools/test_dma_bridge.sh` | Initial synchronized fork | 4,412 C checks and 54 Rust tests passed |
| `cargo test -p nv-rs-core rmapi::client --lib` | #540 ABI correction | 19 passed |
| `python3 tools/test_rmapi_retained_retry.py` | #540 lifecycle correction | 36 passed |
| `python3 tools/test_pm_runtime_admission.py` | #540 lifecycle correction | 18 passed |
| `python3 tools/test_nvdriver_failed_first_open.py kernel-open/nvidia/gpu_owner.c src/nvidia/kernel/ga10x.rs` | #540 lifecycle correction | 8 normal C + 7 EDU C + 6 Rust scenarios passed |
| `cargo test -p nv-rs-core pcie_bif --lib` | #540 integration of #516 | 7 passed |
| `python3 tools/test_cuda_preflight.py` | #494 tool corrections | 18 passed |
| `python3 tools/test_cuda_replay_preflight.py` | #494 tool corrections | 33 passed |
| `python3 tools/test_prepare_r580_userspace_receipt.py` | #494 tool corrections | 4 passed |
| `python3 tests/offline/test_ioctl_capture.py` | #494 tool corrections | 10 passed |
| `python3 tools/test_ga10x_prepare_handler.py /tmp/nvdriver-runtime-rmapi-node.c` | #494 fixture with actual #540 fc4889d5 source extracted by git show | 44 passed |
| `python3 tools/test_ga10x_firmware_request.py src/nvidia/kernel/ga10x_gsp.rs src/nvidia/src/gpu/gsp_image.rs` | #632 transactional replacement | 14 passed, including 40 failure combinations |
| `cargo test -p nv-rs-core gpu::gsp_image --lib` | Initial #632 selection correction | 5 passed |
| `make -j2 modules` | #540 lifecycle correction | Passed, including the code-generation gate |
| `make -j2 modules` | #632 transactional replacement | Passed, including the code-generation gate |
| `python3 tools/test_ga10x_work_submit.py` | Recovered integration 011b8340 | 12 passed |
| `python3 tools/test_nvdriver_failed_first_open.py kernel-open/nvidia/gpu_owner.c src/nvidia/kernel/ga10x.rs` | Recovered integration 011b8340 | 8 normal C + 7 EDU C + 6 Rust passed |
| `make -j2 modules` | Integrated runtime/tools 9398478c after linker-root correction | Passed, including all code-generation checks |
| `sh tools/vm/build_guest_test.sh` | Integration 2bb26e79 | Actual guest module compilation and all 9 static Rust-object checks passed |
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

#540 still needs complete admission checks for RM operations through existing descriptors during removal and exact UVM channel-stop error propagation. Persistent recovery across reload invocations is completed in 0649872d and validated below. The source-level fix for #628 still lacks the repository-required closed-binary REA evidence. See the audit for each issue's acceptance conditions.

Offline host fixtures simulate OS, hardware and scheduling boundaries. They do not prove real concurrent kernel execution, stopped physical DMA, successful GPU reload, PM behavior or new CUDA results. The tests above validate their specified revisions and the stated host fixtures. The earlier runtime/tool builds at 9398478c and 2bb26e79 were followed by the full 7b10446d integration checks below. No integrated runtime/tool build includes #632 or executes a physical GPU reload.

### Firmware merge deferred

#632 remains separate from fork master. The runtime branch's fallible DMA cleanup contract requires staged Booter descriptors to survive a failed unmap/release. A direct merge can drop the temporary Hs heap while a C DMA-context slot remains allocated; normal close then returns EBUSY and the current GA10x retry path cannot reconstruct the discarded Rust descriptor. This is a source-confirmed conditional retention problem, without hardware reproduction or a use-after-free claim. Staging-retirement ownership and fault-injection coverage must be added before integrating the two branches.

The original Codex session was recovered after the temporary disconnection. The interrupted merge was verified, aborted, and replaced by a fast-forward pull of the reviewed integration. The first combined build exposed obsolete linker-retention entries for the retired single-item page-pool and UVM DMA functions. Removing only those entries in a200bf00 and updating the matching guest root in 1993bc41 resolved the build failures.

The production module at 9398478c passed every static gate with IBT enforcement enabled, a maximum conservative function stack of 1,016 bytes, zero unresolved code targets and zero code relocation targets lacking ENDBR. Module SHA-256: `c3e9ad6389a2d6494ee4bac9a791ddfea422b4e722f92013290e2ab7a2912c5a`; Rust object SHA-256: `825220d1658530898810bfe62a012077ecd753574bd5390b37165f718949a227`. The guest build at 2bb26e79 passed all nine static object checks with a 1,016-byte maximum frame. These checks retain the stated warnings and are not hardware-execution results.

## Final delivery revisions and checks

| Component | Final code revision |
|---|---|
| Upstream geometry integration, merged #633 | `42ec794956df38c2f85e480fa917ed69d073b0c1` |
| Persistent reload recovery correction | `0649872ddff01ab1ec8d334b7771bb82377a51c1` |
| #540 runtime after latest upstream | `e02d80579d18567c29b5d4880809b3cdfe9ef914` |
| #494 tools and explicit EDU geometry fixture | `8b7656ba7361d23b9740ee898af5424edc7d5db8` |
| Tested runtime/tool integration | `7b10446d9686920ebbb76e0addf565ba17923915` |
| Separate #632 firmware branch after latest upstream | `5132b7a905949dcf24fa294605bcd222ac64fc10` |

The normalized final reload sources passed **47/47** production-script fixture tests in the original Codex workspace (99.945 seconds). The helper SHA-256 is `cd920205c86b159b41127a50c18e89cc9a2130fa3503e6d293497308de68608b`; shell SHA-256 is `1c2e680a03bbd9f7e526f8d0421e85475a12132ebd4536ffceb903f67e3b03d7`. The journal stores the first origin before teardown, validates its BDF/boot/kernel and data schema, retains a root transaction flock across child processes, and restores the original service and standard alias set on a later invocation. Signal, concurrency, unsafe-file and two-invocation cases use real processes and file operations; module/service/mount behavior is simulated. Independent helper checks overlap the main suite and are not counted as 15 additional unique cases.

All eight steps below passed at 7b10446d under the shared Cargo owner lock:

| Command | Result |
|---|---|
| `python3 tools/test_rmapi_retained_retry.py` | 36 passed |
| `cargo test -p nv-rs-core rmapi::gpu --lib` | 63 passed; 1 ignored: original_gpu_object_record requires NV_RS_RMAPI_GPU_ORACLE |
| `make -j2 modules` | Production module and every static code-generation gate passed |
| `sh tools/vm/build_guest_test.sh` | Actual EDU module build and all 9 guest-object checks passed |
| `sh tools/vm/build_initramfs.sh` | Passed, producing the image used in both runs |
| `python3 tools/vm/run_guest.py` | Passed, exit 0, no timeout |
| `python3 tools/vm/run_guest.py --iommu` | Passed, exit 0, no timeout |
| `python3 tests/vm/test_result_gate.py` | 2 passed |

The explicit eleven-register EDU patch preserves the old 30 values, returns all 41 attach values, and still rejects unknown offsets without changing output. An injected read failure still prevents attach publication. The old fixture reproduces the incomplete attach reported after #633. The final ordinary and IOMMU QEMU runs qualify this simulated regression, while physical GP100 RAM-type and per-board clock questions remain open.

The final production module has SHA-256 `3661231bbfbb21044cb333df5099122651982c18423123735eef058ce60fefc5`; its Rust object has SHA-256 `4a35a46fb4269d4d163419727c549b2f39a83efdf51bd71fac465276228c8bea`. Maximum conservative function stack is 1,016 bytes and IBT enforcement is enabled. The EDU module SHA-256 is `7fca8d7cadc94a37b7f508798e7359699a0194152aef87359bb7772eb8e8e40f`; both guests used initramfs SHA-256 `997e80bb0a267ebd939ba03b3bd78034bfd018b29e7c31965ac8627505cac38c`.

The separate 5132b7a9 firmware branch passed the **14-case** selection/Booter suite, including **40** staging-failure combinations, and `make -j2 modules`. Its maximum conservative stack is **984 bytes**; module SHA-256 is `dff0e7c7db5b5e29ac06410ce8be12d1b382be1bc9149d110b1f545681715d2e`. These branch results do not qualify combination with #540's fallible DMA-retirement contract.

### Saved evidence

- [Validation bundle](maintenance-20261206/validation.json): exact revisions, command exits, production and guest checks, full guest runtime records, firmware-branch code-generation evidence and serial hashes. The large per-function guest frame maps are omitted from this bundle; the hash of the original complete guest code-generation report is recorded.
- [Ordinary EDU serial log](maintenance-20261206/guest-serial.log).
- [IOMMU EDU serial log](maintenance-20261206/guest-iommu-serial.log).

The original historical reports retain their prior contents and identities. These new dated files contain this maintenance run's evidence. No upstream PR was merged and no issue was closed by this run. The audit's final refresh covers **56 open issues and 63 open PRs**, with original and incremental review depths stated explicitly.
