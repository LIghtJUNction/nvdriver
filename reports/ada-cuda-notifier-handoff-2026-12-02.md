# Ada CUDA notifier handoff — 2026-12-02

**Transition update (2026-12-03T00:01:53.322595+08:00):** the human approved the R580 comparison. The neutral
boot override and verified firmware are installed; the running R620 driver is unchanged.
Await the user-performed reboot, then follow the [approved transition](ada-cuda-r580-transition-2026-12-02.md).
Real AD107 CUDA acceptance is still pending.

Follow-up: the final readiness gate now passes 39 checks (1007 Rust tests passed, 124 ignored), and the original 580 modules, firmware and userspace are prepared. See the [current readiness receipt](ada-cuda-r580-readiness-2026-12-02.json) and [proposed transition](ada-cuda-r580-transition-2026-12-02.md). The notifier-focused snapshot below records the earlier checkpoint.

The work-submit notifier now follows the observed NVIDIA 580.178.04 field layout and publication order, and its control response preserves notification failures. The full validation gate passed. Physical Ada CUDA acceptance remains pending: the running module is still R620, and a genuine stock 580 golden has not been captured.

## Changes and contract evidence

The notifier writes `info16`, `info32`, timestamp high 32 bits, timestamp low 32 bits, then the final 16-bit status. A bridge failure stops subsequent writes and reaches the control response. The no-notifier case still returns the generated token successfully.

Mapping a failed project bridge write to `NV_ERR_INVALID_STATE` (`0x40`) is this project's policy. The original driver fills mapped memory directly; its individual stores do not return bridge-style status values. REA establishes the native mapping checks, field layout, final status store, and propagation of the notifier routine's result through the getter.

The original R580 STOP entry returns `void`. That interface is preserved and is not counted as a fix. POST_EVENT delivery and user-thread wakeup remain unverified. No finding in this checkpoint establishes the cause of the earlier context-creation hang.

Evidence: [contract ledger](ada-cuda-notifier-580-rea/contract.json), [notifier evidence](ada-cuda-notifier-580-rea/notifier.json), and [STOP evidence](ada-cuda-notifier-580-rea/stop.json).

## Validation

| Validation set | Result | Scope |
| --- | --- | --- |
| Complete `validate_all` gate | Exit 0; 38 PASS, 0 FAIL, 2 optional SKIP | Includes 1,007 Rust tests; EDU MSI-X/INTx, IOMMU, and isolated production guest checks passed |
| Independent CLI checks after the full gate | 20/20 PASS | Separate from the full gate's counts |
| Tightened module-identity preflight | 14/14 host tests PASS; the sandbox suite also passed | Both srcversion and GNU build ID are required to match |
| Live read-only preflight | Exit 1, expected refusal | Loaded/candidate srcversion and build ID differ; loaded ABI and selected stock golden are R620. Isolated R580 libraries match, with no library-version blocker |

The complete gate ran from `2026-12-02T14:00:08.941833Z` to `2026-12-02T14:03:34.782560Z` (UTC). See the [run receipt](../target/cuda-notifier-preflight-run.json), [complete log](../target/cuda-notifier-preflight-validate-all.log), and [final checks](../target/cuda-notifier-preflight-final-checks.json). The final-check receipt SHA-256 is `acd0ce90de120df77110f9ed578b83d448469f183f53d5beec72041669b5f234`.

No physical GPU workload, module unload, reboot, or system installation was performed in this round.

## Candidate and running environment

| Item | Verified value or state |
| --- | --- |
| Candidate SHA-256 | `72092c6e11e2b06bf847f204f6ff740b0c2831d10a3b2bc41695e269c136b778` |
| Candidate GNU build ID | `608977a248baac452ab5bdb40511986746354b61` |
| Candidate srcversion | `AE8961008BA81E61FFD436A` |
| Loaded R620 GNU build ID | `a4092eb09c21b85529db21e8b1d808c3aa22a201` |
| Current boot | Healthy; loaded module lacks `prepare_reload` |
| Next-boot configuration | Still contains R620 settings; alignment with the R580 candidate is pending |

The previous candidate and current candidate share the same srcversion but have different GNU build IDs. The preflight therefore requires both identifiers to match the loaded module. Its live metadata check correctly refused the current R620 environment.

Four original R580 userspace ELF files and four loader symlinks have been prepared in isolation and individually verified against the expected files and link targets. No ELF was executed. Stock R580 modules and firmware are being prepared offline. Stock modules have not been compiled or installed, and no stock R580 golden is available.

## Remaining acceptance conditions

1. Complete the stock module and firmware preparation for the intended kernel, and establish a validated R580 startup and recovery procedure. Reconcile installation, boot configuration, and initramfs before any planned transition; the loaded R620 module has no `prepare_reload` entry.
2. Obtain a successful genuine stock 580.178.04 capture with matching userspace. Set `NV_CAPTURE_UVM_ABI=580` explicitly for stock capture, and retain its provenance and results without relabeling historical R620 captures.
3. After the environment and health gates pass, run the authorized bounded Ada CUDA context-create/destroy acceptance against the patched candidate and compare with the stock golden. Trace POST_EVENT delivery and user wakeup where reached; determine hang causality from the observed execution path.
