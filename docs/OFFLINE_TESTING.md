# Offline RM and GSP property tests

Run the deterministic host tests from the repository root:

```sh
cargo test -p nv-rs-core --lib rmapi::fuzz_tests
```

The RM tests exercise the same `ControlNode::prepare` and `ControlNode::execute` entry
points used by the kernel adapter, with a modelled GV100 and inputs generated from a
fixed seed. They check bounded copy plans, defined status codes, and deterministic
results. The codec tests cover MMU entries, GSP RPC framing, RM control and allocation
headers, and CrashCat packet decoding.

Set `NV_RS_FUZZ_ITERS` to increase the number of generated cases. The suite runs
without a GPU or a loaded kernel module.

## Validation fixtures

These nine `tools/validate_all.sh` steps passed in a temporary directory containing
only the source files and test scripts. The run had no `target/` directory or
captured ioctls. The CUDA replay and restore tests generate their own fixtures.

| Step | Wall time (s) |
| --- | ---: |
| `nvdriverctl` | 0.44 |
| `dev_reload_gate` | 2.98 |
| `dev_health_userspace` | 2.39 |
| `cuda_preflight` | 0.09 |
| `cuda_replay_preflight` | 2.44 |
| `capture_restore_preflight` | 0.79 |
| `ga10x_work_submit` | 1.20 |
| `ga10x_dma_retirement` | 0.32 |
| `ga10x_prepare_handler` | 0.30 |

The steps added 10.94 seconds in one sequential run on Arch Linux x86_64.

## QEMU control check

For an isolated production-module control check, set
`NV_RS_LIVE_CONTROL_GUEST=1` when running `bash tools/validate_all.sh`.
The control probe loads and unloads the built module in QEMU/KVM without
PCI passthrough.
